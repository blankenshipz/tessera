"""``tessera agent doctor``: each check's verdict, the exit codes, and that nothing leaks."""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import tessera_control
from tessera_control import agent_doctor
from tessera_control.agent_research_review import ReviewError
from tessera_control.cli import parser

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
SECRET = "planted-secret-value"
BEARER = f"Bearer {SECRET}"
AGENT = "chem-researcher"
POLICY = {"version": 1, "agent": AGENT, "project_id": "p1"}
PROFILE = {**POLICY, "goal": f"Study {SECRET}.", "tools": ["stop"]}
# The smallest entry that the host's own loader accepts.
TOOL = {
    "name": "tessera_example",
    "method": "GET",
    "path": "/example",
    "permission": "read",
    "input_schema": {"type": "object", "description": SECRET},
    "mutates": False,
    "idempotent": True,
    "idempotency_key_required": False,
    "refusal_codes": [],
}
MANIFEST = {"manifest_version": 2, "tools": [TOOL]}
# The real list needs the optional mcp extra; test_agent_doctor_live_e2e.py checks that one.
MODULES = ("tessera_agent.agent_supervisor", "tessera_control.tool_registry")
LIVE = (200, {"status": "live"})
READY = (200, {"status": "ready"})
FRESH = {"agent": AGENT, "state": "idle", "reported_at": NOW.isoformat()}


class Control:
    """A fake control plane: path suffix -> answer or exception; records every call."""

    def __init__(self, live=LIVE, ready=READY, agents=(200, {"agents": [FRESH]})):
        self.answers = {"/health/live": live, "/health/ready": ready, "/projects/p1/agents": agents}
        self.calls = []

    def __call__(self, origin, timeout):
        def get(path, authorization):
            self.calls.append((path, authorization))
            answer = self.answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer

        return get


def _doctor(*argv, control=None, environment=None, modules=MODULES):
    """(exit code, checks by id, text); every run also checks for a leak in both formats."""
    arguments = parser().parse_args(["agent", "doctor", *map(str, argv)])
    control = control or Control()
    options = {
        "environment": environment or {},
        "make_transport": control,
        "now": NOW,
        "modules": modules,
    }
    text, blob = [], []
    code = agent_doctor.run(arguments, out=text.append, **options)
    arguments.json = True
    assert agent_doctor.run(arguments, out=blob.append, **options) == code
    result = json.loads(blob[0])
    assert SECRET not in text[0] + blob[0] and "\x1b" not in text[0]
    assert result["ok"] is (code == 0) and "Result: " in text[0]
    assert sum(result["summary"].values()) == len(result["checks"])
    assert all(check.get("hint") for check in result["checks"] if check["status"] != "pass")
    return code, {check["id"]: check for check in result["checks"]}, text[0]


def _write(path, document, mode=0o600):
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    path.chmod(mode)
    return path


@pytest.fixture
def owner(tmp_path):
    header = _write(tmp_path / "owner", f"Authorization: {BEARER}\n")
    return ["--owner-header", header, "--project-id", "p1"]


@pytest.fixture
def agents(tmp_path):
    directory = tmp_path / "agents"
    directory.mkdir(mode=0o700)
    _write(directory / f"{AGENT}.json", PROFILE)
    _write(directory / f"{AGENT}.policy.json", POLICY)
    _write(directory / agent_doctor.MANIFEST_NAME, MANIFEST)
    return directory


def test_everything_healthy_passes_and_health_is_asked_without_a_credential(owner, agents):
    control = Control()
    trusted = ["--trusted-uid", os.getuid(), "--state-dir", agents]
    code, checks, text = _doctor(*owner, "--agents-dir", agents, *trusted, control=control)
    assert code == 0 and {check["status"] for check in checks.values()} == {"pass"}
    assert control.calls[:3] == [
        ("/health/live", None),
        ("/health/ready", None),
        ("/projects/p1/agents", BEARER),
    ]
    assert "hint:" not in text


def test_what_was_not_asked_for_is_a_warning_not_a_pass():
    code, checks, _ = _doctor()
    assert code == 0
    unchecked = {i for i, check in checks.items() if check["message"] == "not checked"}
    assert unchecked == {
        "state.dir", "agents.files", "agents.manifest",
        "owner.header", "owner.access", "hosted.agents",
    }  # fmt: skip
    assert all(checks[i]["status"] == "warn" for i in unchecked)


@pytest.mark.parametrize(
    "live",
    [
        ReviewError("Control service not running or refusing connections", kind="refused"),
        ReviewError("Control service slow", kind="timeout"),
        (200, {"status": "another service"}),
        (404, None),
    ],
)
def test_the_credential_is_not_sent_unless_tessera_answers(owner, live):
    control = Control(live=live)
    code, checks, _ = _doctor(*owner, control=control)
    assert code == 1 and checks["control.live"]["status"] == "fail"
    assert checks["owner.access"]["status"] == "warn"
    assert all(authorization is None for _, authorization in control.calls)


def test_not_ready_names_only_a_code_shaped_reason():
    for reason, shown in (("runner_not_ticked", True), ("Free text\x1b[2J", False)):
        control = Control(ready=(503, {"status": "unready", "reason": reason}))
        code, checks, _ = _doctor(control=control)
        assert code == 1 and checks["control.ready"]["status"] == "fail"
        assert ("(" in checks["control.ready"]["message"]) is shown


@pytest.mark.parametrize("url", ["https://127.0.0.1:1", "http://example.com:80", "http://["])
def test_a_control_url_that_is_not_loopback_is_never_contacted(owner, url):
    control = Control()
    code, checks, _ = _doctor(*owner, "--control-url", url, control=control)
    assert code == 1 and checks["control.url"]["status"] == "fail" and control.calls == []


@pytest.mark.parametrize(
    ("answer", "hint"),
    [
        ((401, None), "expired, revoked or wrong"),
        ((403, {"detail": "no"}), "permissions"),
        ((403, {"detail": {"code": "owner_route_denied"}}), "not an agent credential"),
        ((404, {"detail": SECRET}), "--project-id"),
        ((200, {"agents": "x"}), "--control-url"),
        (ReviewError("Control service slow", kind="timeout"), "timed out"),
    ],
)
def test_a_refused_credential_gets_its_own_hint(owner, answer, hint):
    code, checks, _ = _doctor(*owner, control=Control(agents=answer))
    assert code == 1 and checks["owner.access"]["status"] == "fail"
    assert hint in checks["owner.access"]["hint"]
    assert checks["hosted.agents"]["status"] == "warn"


def test_a_bad_header_file_fails_and_is_not_used(tmp_path, owner):
    header = owner[1]
    link = tmp_path / "link"
    link.symlink_to(header)
    public = _write(tmp_path / "public", f"Authorization: {BEARER}\n", 0o644)
    malformed = _write(tmp_path / "malformed", SECRET)
    unsendable = _write(tmp_path / "unsendable", f"Authorization: {BEARER}\u2028x\n")
    for path in (link, public, malformed, unsendable, tmp_path / "missing"):
        control = Control()
        code, checks, _ = _doctor("--owner-header", path, "--project-id", "p1", control=control)
        assert code == 1 and checks["owner.header"]["status"] == "fail"
        assert len(control.calls) == 4  # two runs of the two health routes only


def test_hosted_agents_that_need_attention_are_warnings(owner):
    def agent(name, **fields):
        return {**FRESH, "agent": name, **fields}

    at = (NOW - timedelta(seconds=181)).isoformat()
    found = [
        FRESH,
        agent("old", reported_at=at),
        agent("new", reported_at=None),
        agent("resting", paused=True),
        agent("dead", killed=True),
        agent("evil\x1b[2J\n$(id)", paused=True),
    ]
    code, checks, text = _doctor(*owner, control=Control(agents=(200, {"agents": found})))
    assert code == 0 and checks["hosted.agents"]["message"].startswith("6 agent(s) listed; 1 ")
    assert text.count("WARN  hosted.agent  ") == 5
    assert "old: STALE, last report 3m 1s ago" in text and "new: never reported" in text
    assert "resting: paused" in text and "tessera agent resume resting" in text
    assert "dead: killed" in text and "tessera agent status 'evil $(id)'" in text
    assert checks["hosted.agents"]["status"] == "pass"
    code, checks, _ = _doctor(*owner, control=Control(agents=(200, {"agents": found[1:]})))
    assert code == 0 and checks["hosted.agents"]["status"] == "warn"  # none of them works
    assert checks["hosted.agents"]["message"].startswith("5 agent(s) listed; 0 ")
    _, checks, _ = _doctor(*owner, control=Control(agents=(200, {"agents": []})))
    assert checks["hosted.agents"]["status"] == "warn"


def test_agent_file_problems_fail(agents):
    trusted = ["--agents-dir", agents, "--trusted-uid", os.getuid()]
    (agents / f"{AGENT}.policy.json").unlink()
    code, checks, _ = _doctor(*trusted)
    assert code == 1 and "[orphan_profile]" in checks["agents.files"]["message"]
    assert checks["agents.manifest"]["status"] == "pass"


def test_manifest_problems_fail(tmp_path, agents):
    good = agents / agent_doctor.MANIFEST_NAME
    link = agents / "link.json"
    link.symlink_to(good)
    cases = {
        agents / "missing.json": "does not exist",
        link: "symbolic link",
        agents: "not a regular file",
        _write(agents / "text.json", SECRET): "not JSON",
        _write(agents / "list.json", [SECRET]): "not a JSON object",
        _write(agents / "empty.json", {"tools": []}): "lists no tools",
        _write(agents / "deep.json", "[" * 200_000): "nested too deeply",
    }
    for path, message in cases.items():
        code, checks, _ = _doctor("--manifest", path, "--trusted-uid", os.getuid())
        assert code == 1 and checks["agents.manifest"]["status"] == "fail"
        assert message in checks["agents.manifest"]["message"]
    # Readable JSON with tools, which the host cannot load: only the exception's class is shown.
    refused = {
        "AttributeError": [1],
        "KeyError": [{"name": SECRET}],
        "ValidationError": [{**TOOL, "permission": SECRET}],
    }
    for name, tools in refused.items():
        path = _write(agents / "refused.json", {**MANIFEST, "tools": tools})
        code, checks, _ = _doctor("--manifest", path, "--trusted-uid", os.getuid())
        found = checks["agents.manifest"]
        assert code == 1 and found["status"] == "fail"
        assert found["message"] == f"the host cannot load the platform manifest ({name})"
        assert "tessera mcp manifest --agent-view" in found["hint"]
    agents.chmod(0o777)  # the file is right and its directory is not
    code, checks, _ = _doctor("--manifest", good, "--trusted-uid", os.getuid())
    agents.chmod(0o700)
    assert code == 1 and "directory" in checks["agents.manifest"]["message"]
    assert "chmod go-w" in checks["agents.manifest"]["hint"]
    assert "tessera mcp manifest" not in checks["agents.manifest"]["hint"]
    if os.getuid() != 0:  # root is the default trusted owner
        assert _doctor("--manifest", good)[0] == 1


def test_api_key_variables_are_reported_by_name_only():
    code, checks, _ = _doctor(environment={"ANTHROPIC_API_KEY": SECRET})
    found = checks["runtime.environment"]
    assert code == 0 and found["status"] == "warn" and "ANTHROPIC_API_KEY" in found["message"]


def test_old_python_and_missing_modules_fail():
    report = agent_doctor.Report()
    agent_doctor.check_runtime(report, {}, version=(3, 10, 4), modules=("tessera_agent.absent",))
    assert [check["status"] for check in report.checks] == ["fail", "fail", "pass"]
    assert "tessera_agent.absent (ModuleNotFoundError" in report.checks[1]["message"]
    assert report.checks[1]["hint"].startswith("reinstall Tessera")


@pytest.mark.parametrize(
    ("absent", "hint"), [("mcp", "mcp extra"), ("pydantic", "dependency"), ("mcp.types", "extra")]
)
def test_a_missing_dependency_is_named(monkeypatch, tmp_path, absent, hint):
    _write(tmp_path / "doctor_probe.py", f"raise ModuleNotFoundError('{SECRET}', name={absent!r})")
    monkeypatch.syspath_prepend(tmp_path)
    code, checks, _ = _doctor(modules=("doctor_probe",))
    assert code == 1 and f"no module named {absent})" in checks["runtime.packages"]["message"]
    assert hint in checks["runtime.packages"]["hint"]


def test_an_old_python_gets_one_sentence_not_a_traceback(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 10, 4, "final", 0))
    with pytest.raises(SystemExit) as stopped:
        importlib.reload(tessera_control)
    assert "Python 3.11 or newer" in stopped.value.code


def test_state_dir_problems_fail(tmp_path):
    for path in (tmp_path / "missing", _write(tmp_path / "file", "x")):
        code, checks, _ = _doctor("--state-dir", path)
        assert code == 1 and checks["state.dir"]["status"] == "fail"


def test_a_path_with_a_nul_byte_is_a_path_problem(owner):
    control = Control()
    argv = ["--state-dir", "a\0b", "--owner-header", "a\0b", "--project-id", "p1"]
    code, checks, _ = _doctor(*argv, control=control)
    assert code == 1 and "control" not in checks
    for name in ("state.dir", "owner.header"):
        assert checks[name]["status"] == "fail" and "not a valid path" in checks[name]["message"]
    for name in ("owner.access", "hosted.agents"):
        assert checks[name]["status"] == "warn"
    assert all(authorization is None for _, authorization in control.calls)


def test_offline_makes_no_call_but_still_reads_the_header(owner):
    control = Control()
    code, checks, _ = _doctor(*owner, "--offline", control=control)
    assert code == 0 and control.calls == []
    assert checks["owner.header"]["status"] == "pass"
    for name in ("control.live", "control.ready", "owner.access", "hosted.agents"):
        assert checks[name]["status"] == "warn" and "--offline" in checks[name]["message"]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_a_bad_timeout_is_a_usage_error(value, capsys):
    with pytest.raises(SystemExit) as stopped:
        agent_doctor.main(["--timeout", value])
    assert stopped.value.code == 2 and "--timeout" in capsys.readouterr().err


@contextmanager
def _serving(answer):
    """A loopback server; ``answer(handler)`` writes each response. Yields (origin, requests)."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            answer(self)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


def _answer(status, body, **headers):
    def write(handler):
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(body)

    return write


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_not_followed(status):
    with _serving(_answer(200, b"{}")) as (elsewhere, reached):
        with _serving(_answer(status, b"", Location=f"{elsewhere}/x")) as (origin, seen):
            assert agent_doctor.http_transport(origin, 5)("/a", BEARER) == (status, None)
    assert seen == [("/a", BEARER)] and reached == []


@pytest.mark.parametrize(
    "body", [b"<html>", b"\xff", b'"' + b"x" * agent_doctor.MAX_BODY_BYTES + b'"']
)
def test_an_oversized_or_non_json_body_is_refused(body):
    with _serving(_answer(200, body)) as (origin, _):
        with pytest.raises(ReviewError) as refused:
            agent_doctor.http_transport(origin, 5)("/a", None)
    assert refused.value.kind == "bad_body"


def test_a_body_at_the_limit_is_read():
    body = b'"' + b"x" * (agent_doctor.MAX_BODY_BYTES - 2) + b'"'
    with _serving(_answer(200, body)) as (origin, _):
        assert agent_doctor.http_transport(origin, 5)("/a", None)[0] == 200


def test_a_proxy_in_the_environment_is_ignored(monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with _serving(_answer(200, b'"proxy"')) as (proxy, proxied):
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, proxy)
        with _serving(_answer(200, b'"control"')) as (origin, _):
            assert agent_doctor.http_transport(origin, 5)("/a", BEARER) == (200, "control")
    assert proxied == []


@pytest.mark.parametrize("part", ["headers", "body"])
def test_the_timeout_is_a_deadline_for_a_dripping_server(part):
    """Each byte comes well within the timeout, so a socket timeout alone would never end this."""
    stop = threading.Event()

    def drip(handler):
        start = b"HTTP/1.0 200 OK\r\n" + (b"X-Slow: " if part == "headers" else b"\r\n")
        try:
            handler.wfile.write(start)
            while not stop.wait(0.05):
                handler.wfile.write(b" ")
        except OSError:
            pass

    with _serving(drip) as (origin, _):
        started = time.monotonic()
        try:
            with pytest.raises(ReviewError) as refused:
                agent_doctor.http_transport(origin, 0.4)("/a", None)
            took = time.monotonic() - started
        finally:
            stop.set()
    assert refused.value.kind == "timeout" and "0.4 s" in str(refused.value)
    assert 0.3 < took < 5


def test_the_real_transport_and_both_entry_points(owner, monkeypatch, capsys):
    from tessera_control.cli import main

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            status, body = {
                "/health/live": LIVE,
                "/health/ready": READY,
                "/projects/p1/agents": (403, {"detail": {"code": "owner_route_denied"}}),
            }[self.path]
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_):
            pass

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    argv = [*map(str, owner), "--control-url", url, "--json"]
    try:
        for call in (lambda: agent_doctor.main(argv), lambda: main(["agent", "doctor", *argv])):
            seen.clear()
            assert call() == 1
            checks = {c["id"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
            assert checks["control.ready"]["status"] == "pass"
            assert "owner-only" in checks["owner.access"]["hint"]
            assert [authorization for _, authorization in seen] == [None, None, BEARER]
    finally:
        server.shutdown()
        server.server_close()
    assert agent_doctor.main([*argv, "--timeout", "1"]) == 1  # nothing listens there now
    checks = {c["id"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert "refusing" in checks["control.live"]["message"]
