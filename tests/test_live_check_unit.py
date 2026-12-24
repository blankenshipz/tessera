"""Unit tests of ``tessera api check`` and ``tessera mcp check`` through the real command line.

The network is an ``httpx.MockTransport`` (or a raw loopback socket for the deadlines) and the
MCP server is a small scripted child process. The real app and server are in
``test_live_check_live_e2e.py``."""

from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tessera_control import live_check_api, live_check_cli, live_check_mcp
from tessera_control.cli import main
from tessera_control.live_check import Report, clean

SRC = Path(__file__).resolve().parents[1] / "src"
TOKEN = "distinctive-SECRET-credential-" + "q7" * 60  # longer than any server text shown whole
INVALID = live_check_api.INVALID_BEARER
SCHEMA = {"openapi": "3.1.0", "paths": {"/health": {"get": {"operationId": "health"}}}}
TOOLS = {
    "tessera_status": {"type": "object", "properties": {}},
    "tessera_get": {"type": "object", "properties": {"id": {"type": "string"}}},
}
RUN_CHECK = live_check_cli.run_check


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in [name for name in os.environ if name.startswith("TESSERA_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "credential"
    path.write_text(TOKEN)
    path.chmod(0o600)
    return path


class FakeApi:
    """Answers as the control API does, except on the paths a test replaces."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.replace = {}

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if path in self.replace:
            answer = self.replace[path]
            answer = answer(request) if callable(answer) else answer
            if answer is not None:
                return answer
        if path == "/me":
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return refusal()
            return httpx.Response(200, json={"kind": "human_session", "role": "human"})
        bodies = {"/health": "ok", "/health/live": "live", "/health/ready": "ready"}
        if path in bodies:
            return httpx.Response(200, json={"status": bodies[path]})
        return httpx.Response(404, json={"detail": "Not Found"})

    @property
    def credentials(self):
        return [request.headers.get("authorization") for request in self.requests]


def transport_for(fake):
    """A MockTransport whose replies are still unread, as they are from a real connection."""

    def answer(request):
        reply = fake(request)
        stream = httpx.ByteStream(reply.content) if reply.is_stream_consumed else reply.stream
        return httpx.Response(reply.status_code, headers=reply.headers, stream=stream)

    return httpx.MockTransport(answer)


def refusal():
    return httpx.Response(
        401, json={"detail": "Unauthorized"}, headers={"WWW-Authenticate": "Bearer"}
    )


def bearer(request):
    return request.headers.get("authorization", "").removeprefix("Bearer ")


@pytest.fixture
def cli(monkeypatch, capsys):
    """Run the command line with --json; returns its exit status and checks by id."""

    def run(*argv, transport=None, popen=subprocess.Popen):
        monkeypatch.setattr(
            live_check_cli, "run_check", partial(RUN_CHECK, transport=transport, popen=popen)
        )
        started = time.monotonic()
        code = main([*map(str, argv), "--json"])
        elapsed = time.monotonic() - started
        out, err = capsys.readouterr()
        document = json.loads(out)  # exactly one JSON value, or this raises
        assert set(document) == {"ok", "checks", "summary"}
        assert document["ok"] is (code == 0) is (document["summary"]["fail"] == 0)
        assert sum(document["summary"].values()) == len(document["checks"])
        assert TOKEN[:40] not in out + err
        checks = {check["id"]: SimpleNamespace(**check) for check in document["checks"]}
        return SimpleNamespace(code=code, checks=checks, elapsed=elapsed, out=out)

    return run


@pytest.fixture
def api(cli, monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(live_check_api, "generate_openapi", lambda: SCHEMA)

    def run(*argv, **replace):
        fake.replace.update(replace.pop("replace", {}))
        result = cli("api", "check", *argv, transport=transport_for(fake))
        assert {request.method for request in fake.requests} <= {"GET"}
        return result

    return SimpleNamespace(run=run, fake=fake)


def assert_failed(result, id, *texts):
    check = result.checks[id]
    assert result.code == 1 and check.status == "FAIL", check
    for text in texts:
        assert text in check.message, check
    assert check.hint
    return check


# -- arguments -------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["api", "mcp"])
@pytest.mark.parametrize(
    "option,value",
    [
        *(("--timeout", value) for value in ("0", "-1", "nan", "inf", "120.5", "soon")),
        *(("--mcp-timeout", value) for value in ("0", "nan", "121")),
        *(("--max-bytes", value) for value in ("0", "1023", "67108865", "1e6", "-5")),
        ("--server-command", ""),
        ("--server-command", "'unclosed"),
        ("--no-such-option", "x"),
    ],
)
def test_usage_errors_exit_2(command, option, value, capsys):
    with pytest.raises(SystemExit) as caught:
        main([command, "check", f"{option}={value}"])
    assert caught.value.code == 2
    out, err = capsys.readouterr()
    assert out == "" and option in err and "Traceback" not in err


@pytest.mark.parametrize("argv", [["api"], ["mcp"], ["api", "chek"], ["mcp", "check", "--mcp"]])
def test_incomplete_or_unknown_commands_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as caught:
        main(argv)
    assert caught.value.code == 2
    err = capsys.readouterr().err
    # A missing subcommand prints the usage; an unknown one gets a short error and a hint
    # (a mistyped command is told the closest one) instead of the usage line.
    assert "usage:" in err or ("error:" in err and "hint: " in err and "--help" in err)
    if argv == ["api", "chek"]:
        assert "did you mean " in err and "check" in err


@pytest.mark.parametrize(
    "url",
    [
        "http://user:hunter2@127.0.0.1:1",
        "http://127.0.0.1:notaport",
        "http://control.example",
        "ftp://127.0.0.1",
        "http://127.0.0.1/hunter2",
        "",
    ],
)
def test_an_unusable_url_sends_nothing_and_is_not_repeated(api, url):
    result = api.run("--control-url", url or " ")
    assert_failed(result, "api.url")
    assert api.fake.requests == [] and "hunter2" not in result.out


def test_options_default_to_the_environment(api, monkeypatch, token_file):
    monkeypatch.setenv("TESSERA_CONTROL_URL", "http://127.0.0.1:4321/")
    monkeypatch.setenv("TESSERA_AGENT_TOKEN_FILE", str(token_file))
    assert api.run().checks["auth.credential"].status == "PASS"
    assert {str(request.url.copy_with(path="/")) for request in api.fake.requests} == {
        "http://127.0.0.1:4321/"
    }
    api.fake.requests.clear()
    api.run("--control-url", "http://127.0.0.1:4322")  # an option wins
    assert {request.url.port for request in api.fake.requests} == {4322}


def test_unusable_ca_file_sends_nothing(api, tmp_path):
    for content in (None, "not PEM"):
        path = tmp_path / "ca.pem"
        if content is not None:
            path.write_text(content)
        assert_failed(api.run("--ca-file", path), "api.ca_file", "nothing was sent")
    assert api.fake.requests == []


# -- happy path and output -------------------------------------------------------------------


def test_healthy_server(api, token_file):
    without = api.run()
    assert without.code == 0
    assert {id for id, c in without.checks.items() if c.status != "PASS"} == {"auth.credential"}
    assert without.checks["auth.credential"].status == "WARN"
    assert set(api.fake.credentials) == {None, f"Bearer {INVALID}"}
    with_token = api.run("--token-file", token_file)
    assert with_token.code == 0 and {c.status for c in with_token.checks.values()} == {"PASS"}
    # Sent once, last, and only after both refusals.
    assert api.fake.credentials.count(f"Bearer {TOKEN}") == 1
    assert api.fake.credentials[-3:] == [None, f"Bearer {INVALID}", f"Bearer {TOKEN}"]


def test_text_output(api, monkeypatch, capsys):
    transport = transport_for(api.fake)
    monkeypatch.setattr(live_check_cli, "run_check", partial(RUN_CHECK, transport=transport))
    assert main(["api", "check"]) == 0
    out = capsys.readouterr().out
    assert "PASS  api.live" in out and "WARN  auth.credential" in out and "hint: " in out
    assert out.splitlines()[-1] == "Result: ok (7 passed, 1 warning, 0 failed)"


# -- deadlines -------------------------------------------------------------------------------


@pytest.mark.parametrize("slow", ["headers", "body"])
def test_a_slow_reply_fails_within_the_deadline(api, slow):
    release = threading.Event()

    def trickle():
        for _ in range(100):
            yield b" "
            release.wait(0.05)

    def answer(_):
        if slow == "headers":
            release.wait(10)
            return None
        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=trickle())

    try:
        result = api.run("--timeout", "0.3", replace={"/health": answer})
    finally:
        release.set()
    assert_failed(result, "api.health", "no complete reply within 0.3s")
    assert result.checks["api.ready"].status == "PASS"  # the others still ran
    assert 0.3 <= result.elapsed < 3


@pytest.mark.parametrize("slow", ["headers", "body"])
def test_a_slow_socket_fails_within_the_deadline(cli, monkeypatch, slow):
    monkeypatch.setattr(live_check_api, "generate_openapi", lambda: SCHEMA)
    stop = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        with listener:
            connection, _ = listener.accept()
        with connection:
            if slow == "body":
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 1000\r\n\r\n"
                )
            while not stop.wait(0.05):  # each byte arrives well inside a per-read timeout
                try:
                    connection.sendall(b"H" if slow == "headers" else b" ")
                except OSError:
                    return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        result = cli("api", "check", "--control-url", url, "--timeout", "0.4")
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()
    assert_failed(result, "api.live", "no complete reply within 0.4s")
    assert result.checks["api.ready"].status == "WARN"  # not tried
    assert 0.4 <= result.elapsed < 3


# -- replies that are not the control API's --------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_fail_and_are_not_followed(api, token_file, status):
    moved = httpx.Response(status, headers={"Location": "http://127.0.0.1:9/elsewhere"})
    result = api.run(
        "--token-file", token_file, replace={"/health/live": moved, "/me": lambda _: moved}
    )
    for id in ("api.live", "auth.missing", "auth.invalid"):
        assert_failed(result, id, f"HTTP {status} redirect (not followed)")
    assert {request.url.path for request in api.fake.requests} == {
        *("/health/live", "/health", "/health/ready", "/openapi.json", "/me")
    }
    assert f"Bearer {TOKEN}" not in api.fake.credentials


def test_an_oversized_body_stops_at_the_cap(api):
    sent = []

    def endless():
        for _ in range(1000):
            sent.append(1)
            yield b" " * 512

    big = httpx.Response(200, headers={"Content-Type": "application/json"}, content=endless())
    result = api.run("--max-bytes", "2048", replace={"/health": big})
    assert_failed(result, "api.health", "over 2048 bytes")
    assert len(sent) == 5  # the first chunk past the cap ends the read


@pytest.mark.parametrize(
    "reply,text",
    [
        (httpx.Response(200, html="<p>Sign in</p>"), "content type 'text/html', not JSON"),
        (httpx.Response(200, content=b'{"status":"ok"}'), "content type 'missing'"),
        (httpx.Response(200, headers={"Content-Type": "application/json"}), "not valid JSON"),
        (
            httpx.Response(
                200, headers={"Content-Type": "application/json"}, content=b'{"status": NaN}'
            ),
            "not valid JSON",
        ),
        (
            httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"[" * 9999),
            "not valid JSON",
        ),
        (httpx.Response(200, json=["ok"]), "without status 'ok'"),
        (httpx.Response(200, json={"status": "live"}), "without status 'ok'"),
        (httpx.Response(500, json={"status": "ok"}), "HTTP 500"),
    ],
)
def test_other_bodies_fail(api, reply, text):
    assert_failed(api.run(replace={"/health": reply}), "api.health", text)


def test_a_compressed_body_that_was_not_requested_fails(api):
    headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
    squeezed = httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"\x1f\x8b"))
    assert_failed(api.run(replace={"/health": squeezed}), "api.health", "compressed body")


def test_connection_refused(cli, monkeypatch):
    monkeypatch.setattr(live_check_api, "generate_openapi", lambda: SCHEMA)
    with socket.socket() as held:  # bound but not listening: refused, and nobody can take it
        held.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{held.getsockname()[1]}"
        result = cli("api", "check", "--control-url", url)
    check = assert_failed(result, "api.live", "refused")
    assert "tessera serve" in check.hint
    assert result.checks["auth.invalid"].status == "WARN"
    assert result.checks["api.openapi"].status == "PASS"  # still checked, in process


# -- health ----------------------------------------------------------------------------------


def test_wrong_live_body_and_not_ready_fail(api):
    result = api.run(
        replace={
            "/health/live": httpx.Response(200, json={"status": "up"}),
            "/health/ready": httpx.Response(503, json={"reason": "migration\x1b[31m_needed"}),
        }
    )
    assert_failed(result, "api.live", "without status 'live'")
    # Server text cannot reach the terminal as an escape sequence.
    assert_failed(result, "api.ready", "HTTP 503", "migration?[31m_needed")


def test_health_warnings_are_shown(api):
    warned = httpx.Response(200, json={"status": "ready", "warnings": ["runner_disabled"]})
    result = api.run(replace={"/health/ready": warned})
    assert result.code == 0 and result.checks["api.ready"].status == "WARN"
    assert "runner_disabled" in result.checks["api.ready"].message


# -- authentication --------------------------------------------------------------------------


def test_a_server_that_does_not_authenticate_never_gets_the_credential(api, token_file):
    anyone = httpx.Response(200, json={"kind": "human_session"})
    result = api.run("--token-file", token_file, replace={"/me": lambda _: anyone})
    assert_failed(result, "auth.missing", "HTTP 200, expected 401")
    assert_failed(result, "auth.invalid", "HTTP 200, expected 401")
    assert result.checks["auth.credential"].status == "WARN"
    assert "not sent" in result.checks["auth.credential"].message
    assert f"Bearer {TOKEN}" not in api.fake.credentials


def test_an_accepted_invalid_bearer_never_gets_the_credential(api, token_file):
    def me(request):
        return httpx.Response(200, json={"kind": "agent"}) if bearer(request) else None

    result = api.run("--token-file", token_file, replace={"/me": me})
    assert result.checks["auth.missing"].status == "PASS"
    assert_failed(result, "auth.invalid", "an invalid credential", "HTTP 200")
    assert f"Bearer {TOKEN}" not in api.fake.credentials


def test_a_401_without_the_challenge_is_not_the_control_api(api, token_file):
    bare = httpx.Response(401, json={"detail": "Unauthorized"})
    result = api.run("--token-file", token_file, replace={"/me": lambda _: bare})
    assert_failed(result, "auth.missing", "without the Bearer challenge")
    assert f"Bearer {TOKEN}" not in api.fake.credentials


def test_a_refused_credential_says_to_renew_it(api, token_file):
    result = api.run("--token-file", token_file, replace={"/me": lambda _: refusal()})
    check = assert_failed(result, "auth.credential", "HTTP 401")
    assert "renew" in check.hint


def test_an_enrolled_agent_is_read_at_its_own_route(api, token_file):
    def me(request):
        return httpx.Response(403, json={"detail": "no"}) if bearer(request) == TOKEN else None

    def status(request):
        if request.headers.get("x-agent-destination") != "planner.local":
            return httpx.Response(403, json={"detail": "no"})
        return httpx.Response(200, json={"actions": ["campaign:read"]})

    replace = {"/me": me, "/external-agent/status": status}
    result = api.run("--token-file", token_file, replace=replace)
    assert "--destination" in assert_failed(result, "auth.credential", "HTTP 403").hint
    result = api.run("--token-file", token_file, "--destination", "planner.local")
    assert result.checks["auth.credential"].status == "PASS"
    assert "scopes campaign:read" in result.checks["auth.credential"].message


@pytest.mark.parametrize("case", ["missing", "mode", "symlink", "empty", "spaces", "binary"])
def test_an_unusable_credential_file_is_not_sent(api, token_file, tmp_path, case):
    path = token_file
    if case == "missing":
        path = tmp_path / "absent"
    elif case == "mode":
        path.chmod(0o644)
    elif case == "symlink":
        path = tmp_path / "link"
        path.symlink_to(token_file)
    else:
        path.write_bytes({"empty": b"", "spaces": b"a b", "binary": b"\xff\xfe\x00"}[case])
    result = api.run("--token-file", path)
    check = assert_failed(result, "auth.credential")
    assert "0600" in check.hint and str(tmp_path) not in result.out
    assert set(api.fake.credentials) == {None, f"Bearer {INVALID}"}


# -- OpenAPI ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document,problem",
    [
        ({**SCHEMA, "x": {"$ref": "#/components/schemas/Gone"}}, "1 unresolved $ref"),
        ({**SCHEMA, "x": {"$ref": "http://control.example/x.json"}}, "1 unresolved $ref"),
        (
            {
                "openapi": "3.1.0",
                "paths": {p: {"get": {"operationId": "same"}} for p in ("/a", "/b")},
            },
            "1 repeated operationId: same",
        ),
        ({"openapi": "3.1.0", "paths": {}}, "no paths"),
        ({"swagger": "2.0", "paths": SCHEMA["paths"]}, "no OpenAPI 3 version"),
        ([], "not a JSON object"),
    ],
)
def test_a_broken_served_schema_fails(api, document, problem):
    result = api.run(replace={"/openapi.json": httpx.Response(200, json=document)})
    assert_failed(result, "api.openapi", "served at /openapi.json", problem)


def test_a_valid_served_schema_passes(api, monkeypatch):
    monkeypatch.setattr(live_check_api, "generate_openapi", lambda: pytest.fail("not needed"))
    document = {
        **SCHEMA,
        "components": {"schemas": {"A/b": {"items": {"$ref": "#/components/schemas/A~1b"}}}},
    }
    result = api.run(replace={"/openapi.json": httpx.Response(200, json=document)})
    assert result.checks["api.openapi"].status == "PASS"
    assert "served at /openapi.json: 1 paths" in result.checks["api.openapi"].message


def test_an_unserved_schema_is_generated_in_process(cli):
    """The real generator, not the fixture's stand-in."""
    result = cli("api", "check", transport=transport_for(FakeApi()))
    check = result.checks["api.openapi"]
    assert check.status == "PASS" and "generated in process" in check.message
    assert int(check.message.rsplit(": ", 1)[1].split()[0]) > 300


def test_other_openapi_answers_and_a_failing_generator(api, monkeypatch):
    broken = httpx.Response(500, json={"detail": "x"})
    assert_failed(api.run(replace={"/openapi.json": broken}), "api.openapi", "HTTP 500")

    def fail():
        raise RuntimeError("/private/path")

    monkeypatch.setattr(live_check_api, "generate_openapi", fail)
    result = api.run("--offline")
    assert result.checks["api.openapi"].status == "WARN" and "/private/path" not in result.out


# -- MCP: a scripted server ------------------------------------------------------------------

SERVER = r"""
import json, signal, sys, time
mode, tools_file, log = sys.argv[1:]
tools = json.load(open(tools_file))
def out(text):
    sys.stdout.write(text); sys.stdout.flush()
def say(**message):
    out(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "exit":
    sys.exit(3)
if mode in ("hang", "stubborn"):
    print("ready", file=sys.stderr, flush=True)
    time.sleep(60)
for line in sys.stdin:
    message = json.loads(line)
    with open(log, "a") as stream:
        stream.write(message["method"] + "\n")
    if "id" not in message:
        continue
    id = message["id"]
    if message["method"] == "initialize":
        if mode == "garbage":
            out("Starting server...\n")
        elif mode == "oversized":
            out("x" * 100000)
        elif mode == "error":
            say(id=id, error={"code": -32000, "message": open(sys.argv[2] + ".token").read()})
        else:
            version = "1999-01-01" if mode == "protocol" else message["params"]["protocolVersion"]
            say(method="notifications/message", params={})  # to be skipped
            say(id=id, result={"protocolVersion": version, "capabilities": {}})
    elif mode == "hang_tools":
        time.sleep(60)
    elif mode == "endless":
        say(id=id, result={"tools": [], "nextCursor": "again"})
    elif mode == "huge_cursor":
        say(id=id, result={"tools": tools[:1], "nextCursor": "c" * 2_000_000})
        time.sleep(60)  # stops reading: sending the cursor back would fill the pipe
    elif mode == "number_cursor":
        say(id=id, result={"tools": tools[:1], "nextCursor": 2})
    elif mode == "paged" and not message["params"]:
        say(id=id, result={"tools": tools[:1], "nextCursor": "2"})
    elif mode == "paged":
        say(id=id, result={"tools": tools[1:]})
    elif mode == "twice":
        say(id=id, result={"tools": tools + tools[:1]})
    elif mode == "leak":
        token = open(sys.argv[2] + ".token").read()
        print(token, file=sys.stderr, flush=True)
        say(id=id, result={"tools": [{"name": "z" * 150 + token}]})
    else:
        say(id=id, result={"tools": tools})
"""


@pytest.fixture
def mcp(cli, tmp_path, token_file, monkeypatch):
    monkeypatch.setattr(live_check_mcp, "registered_tools", lambda: (dict(TOOLS), frozenset()))
    script, manifest = tmp_path / "server.py", tmp_path / "manifest.json"
    offered, log = tmp_path / "tools.json", tmp_path / "log"
    script.write_text(SERVER)
    Path(f"{offered}.token").write_text(TOKEN)
    manifest.write_text(
        json.dumps(
            {"tools": [{"mcp_tool": n, "mcp_input_schema": s} for n, s in TOOLS.items()]}
            # A route without an MCP tool is not part of the comparison.
            | {"extra": "ignored"}
        )
    )

    def run(mode, *argv, tools=TOOLS, timeout="10"):
        offered.write_text(json.dumps([{"name": n, "inputSchema": s} for n, s in tools.items()]))
        log.write_text("")
        children = []

        def popen(*args, **kwargs):
            assert not kwargs.get("shell")
            assert TOKEN not in " ".join(args[0]) + "".join(kwargs["env"].values())
            children.append(subprocess.Popen(*args, **kwargs))
            return children[-1]

        command = shlex.join([sys.executable, "-I", *map(str, (script, mode, offered, log))])
        result = cli(
            *("mcp", "check", "--manifest", manifest, "--token-file", token_file),
            *("--server-command", command, "--timeout", timeout, *argv),
            popen=popen,
        )
        (child,) = children
        assert child.returncode is not None  # ended and reaped, whatever it did
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)
        received = log.read_text().split()
        assert set(received) <= {"initialize", "notifications/initialized", "tools/list"}
        return SimpleNamespace(**vars(result), received=received, child=child)

    return run


@pytest.mark.parametrize("mode", ["ok", "paged"])
def test_mcp_happy_path(mcp, mode):
    result = mcp(mode)
    assert result.code == 0 and {c.status for c in result.checks.values()} == {"PASS"}
    assert "2 live tools" in result.checks["mcp.live.tools"].message
    assert result.received[:3] == ["initialize", "notifications/initialized", "tools/list"]
    assert result.child.returncode == 0  # closing stdin was enough


def test_mcp_fewer_tools_than_the_manifest_is_a_warning(mcp):
    result = mcp("ok", tools={"tessera_status": TOOLS["tessera_status"]})
    assert result.code == 0 and result.checks["mcp.live.optional"].status == "WARN"
    assert "tessera_get" in result.checks["mcp.live.optional"].message


@pytest.mark.parametrize(
    "mode,id",
    [("hang", "initialize"), ("stubborn", "initialize"), ("hang_tools", "tools")],
)
def test_mcp_a_hanging_server_is_ended(mcp, mode, id):
    result = mcp(mode, timeout="1")
    assert_failed(result, f"mcp.live.{id}", "within 1s of starting the server")
    # The deadline, then at most 3.5s to end the server.
    assert 1 <= result.elapsed < 6


def test_mcp_a_server_that_stops_reading_cannot_outlast_the_deadline():
    command = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    started = time.monotonic()
    client = live_check_mcp.StdioClient(live_check_mcp.LiveServer(command, {}, 0.5, 2048))
    try:
        with pytest.raises(live_check_mcp.HandshakeError, match="did not read its input within"):
            client.request("tools/list", {"cursor": "c" * 2_000_000})  # over any pipe buffer
        assert 0.5 <= time.monotonic() - started < 3
    finally:
        client.close()
    assert client._process.returncode is not None
    assert time.monotonic() - started < 6


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_mcp_a_killed_check_ends_its_server(tmp_path, number):
    fifo, manifest = tmp_path / "alive", tmp_path / "manifest.json"
    os.mkfifo(fifo)
    tools = [{"mcp_tool": name, "mcp_input_schema": schema} for name, schema in TOOLS.items()]
    manifest.write_text(json.dumps({"tools": tools}))
    # Holds the FIFO open for as long as it lives, and ignores what a polite end would send.
    server = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "stream = open(sys.argv[1], 'w'); stream.write('up\\n'); stream.flush()\n"
        "time.sleep(30)"
    )
    command = shlex.join([sys.executable, "-I", "-c", server, str(fifo)])
    argv = ["mcp", "check", "--manifest", str(manifest), "--server-command", command]
    code = (
        "import signal, sys\n"
        "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"  # may be inherited as ignored
        "from tessera_control import live_check_mcp\n"
        "live_check_mcp.registered_tools = lambda: ({}, frozenset())\n"
        "from tessera_control.cli import main\n"
        f"sys.exit(main({argv!r}))"
    )
    check = subprocess.Popen(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with fifo.open() as alive:  # waits for the server
            assert alive.readline() == "up\n"
            started = time.monotonic()
            check.send_signal(number)
            assert alive.read() == ""  # end of file: the server is gone
            assert time.monotonic() - started < 10
        assert check.wait(10) == -number  # the usual status
    finally:
        check.kill()
        check.wait()


def test_mcp_signal_handlers_are_kept_and_put_back():
    received, ended = [], []
    client = SimpleNamespace(kill=lambda: ended.append(1))
    before = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP)}

    def handler(number, _):
        received.append(number)

    try:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        with live_check_mcp._EndOnSignal() as guard:
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN  # nohup still works
            signal.raise_signal(signal.SIGTERM)
            assert received == ended == []  # held until the server that is starting is known
            guard.watch(client)
            assert (received, ended) == ([signal.SIGTERM], [1])
        assert signal.getsignal(signal.SIGTERM) is handler
        with live_check_mcp._EndOnSignal() as guard:
            signal.raise_signal(signal.SIGTERM)  # and the server never starts
        assert (received, ended) == ([signal.SIGTERM] * 2, [1])
        with live_check_mcp._EndOnSignal() as guard:
            guard.watch(client)
        assert signal.getsignal(signal.SIGTERM) is handler and len(received) == 2

        def elsewhere():
            with live_check_mcp._EndOnSignal():
                received.append(signal.getsignal(signal.SIGTERM))

        thread = threading.Thread(target=elsewhere)
        thread.start()
        thread.join(5)
        assert received[-1] is handler  # untouched off the main thread
    finally:
        for number, previous in before.items():
            signal.signal(number, previous)


@pytest.mark.parametrize(
    "mode,id,text",
    [
        ("garbage", "initialize", "something other than JSON-RPC"),
        ("oversized", "initialize", "more than 2048 bytes"),
        ("exit", "initialize", "the server"),
        ("error", "initialize", "with an error (code -32000)"),
        ("protocol", "initialize", "speaks protocol 1999-01-01"),
        ("twice", "tools", "listed one twice"),
        ("endless", "tools", "did not end within"),
        ("huge_cursor", "tools", "nextCursor is not a string of at most 4096"),
        ("number_cursor", "tools", "nextCursor is not a string of at most 4096"),
    ],
)
def test_mcp_a_misbehaving_server_fails(mcp, mode, id, text):
    argv = ("--max-bytes", "2048") if mode == "oversized" else ()
    result = mcp(mode, *argv)
    assert_failed(result, f"mcp.live.{id}", text)
    assert result.elapsed < 8


@pytest.mark.parametrize(
    "tools,text",
    [
        ({**TOOLS, "tessera_new": {}}, "tessera_new (not in the manifest)"),
        ({**TOOLS, "tessera_get": {"type": "object"}}, "tessera_get (input schema differs)"),
        ({}, "lists no tools"),
    ],
)
def test_mcp_tools_that_differ_fail(mcp, tools, text):
    assert_failed(mcp("ok", tools=tools), "mcp.live.tools", text)


def test_mcp_server_text_does_not_carry_the_credential(mcp):
    # cli() asserts that no part of it is printed; the name is cut in the middle of the token.
    check = assert_failed(mcp("leak"), "mcp.live.tools", "zzz")
    assert "[redacted]" in check.message


def test_mcp_a_command_that_cannot_start(cli, mcp, tmp_path):
    result = cli("mcp", "check", "--server-command", tmp_path / "absent")
    assert_failed(result, "mcp.live.initialize", "could not be started")


def test_mcp_an_unusable_manifest_or_credential_starts_nothing(cli, tmp_path, token_file):
    def popen(*_, **__):
        raise AssertionError("started")

    bad = tmp_path / "bad.json"
    for text in ("{", "[]", '{"tools": []}', '{"tools": [{"mcp_tool": "tessera_status"}]}'):
        bad.write_text(text)
        argv = ("mcp", "check", "--manifest", bad, "--server-command", "server")
        assert_failed(cli(*argv, popen=popen), "mcp.manifest")
    token_file.chmod(0o644)
    result = cli(
        "mcp", "check", "--server-command", "server", "--token-file", token_file, popen=popen
    )
    assert_failed(result, "auth.credential")
    assert result.checks["mcp.live"].status == "WARN"


def test_mcp_registry_difference_fails(mcp, monkeypatch):
    changed = {"tessera_status": {"type": "string"}, "tessera_new": {}}
    monkeypatch.setattr(live_check_mcp, "registered_tools", lambda: (changed, frozenset()))
    message = assert_failed(mcp("ok"), "mcp.registry").message
    assert "tessera_new (not in the manifest)" in message
    assert "tessera_status (input schema differs)" in message
    assert "tessera_get (not registered)" in message


def test_api_check_with_mcp_does_not_start_the_server_when_authentication_fails(api, token_file):
    anyone = httpx.Response(200, json={})
    argv = ("--mcp", "--token-file", token_file, "--server-command", "/no/such/server")
    result = api.run(*argv, replace={"/me": lambda _: anyone})
    assert "credential was not used" in result.checks["mcp.live"].message


def test_api_check_with_mcp_does_not_start_the_server_without_a_usable_credential(api, token_file):
    token_file.chmod(0o644)
    argv = ("--mcp", "--token-file", token_file, "--server-command", "/no/such/server")
    result = api.run(*argv)
    assert_failed(result, "auth.credential")
    live = result.checks["mcp.live"]
    assert live.status == "WARN" and "the credential file is not usable" in live.message
    assert not any(id.startswith("mcp.live.") for id in result.checks)


def test_mcp_offline_says_how_to_try_the_handshake(cli, monkeypatch):
    monkeypatch.setattr(live_check_mcp, "registered_tools", lambda: (dict(TOOLS), frozenset()))
    live = cli("mcp", "check", "--offline").checks["mcp.live"]
    assert live.status == "WARN"
    assert live.hint == "Run without --offline to try the handshake."


# -- without the mcp extra -------------------------------------------------------------------


@pytest.mark.parametrize("live", [False, True])
def test_a_missing_mcp_package_is_explained(tmp_path, token_file, live):
    """In a new interpreter where ``import mcp`` fails, as without the extra."""
    argv = ["mcp", "check", "--json"]
    argv += (
        ["--token-file", str(token_file), "--project-id", "p", "--destination", "d"]
        if live
        else ["--offline"]
    )
    code = (
        "import sys; sys.modules['mcp'] = None\n"
        "from tessera_control.cli import main\n"
        f"sys.exit(main({argv!r}))"
    )
    environment = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run(
        [sys.executable, "-c", code], env=environment, capture_output=True, text=True, timeout=60
    )
    assert "Traceback" not in done.stderr and done.returncode == int(live), done.stderr
    checks = {check["id"]: check for check in json.loads(done.stdout)["checks"]}
    assert checks["mcp.manifest"]["status"] == "PASS"
    assert checks["mcp.registry"]["status"] == "WARN"
    assert "mcp extra" in checks["mcp.registry"]["hint"]
    assert checks["mcp.live"]["status"] == ("FAIL" if live else "WARN")


# -- secret hygiene --------------------------------------------------------------------------


@pytest.mark.parametrize("output", [[], ["--json"]])
@pytest.mark.parametrize("case", ["ok", "echo", "cut", "refused", "html", "mode"])
def test_the_credential_is_never_printed(
    api, token_file, tmp_path, monkeypatch, capsys, output, case
):
    def me(request):
        if bearer(request) != TOKEN:
            return None
        return {
            "echo": httpx.Response(200, json={"kind": TOKEN, "actions": [TOKEN]}),
            "cut": httpx.Response(200, json={"kind": "k" * 50 + TOKEN, "role": TOKEN[:60]}),
            "refused": httpx.Response(401, json={"detail": TOKEN}),
            "html": httpx.Response(200, headers={"Content-Type": f"text/{TOKEN}"}, text=TOKEN),
        }.get(case)

    api.fake.replace["/me"] = me
    if case == "mode":
        token_file.chmod(0o640)
    transport = transport_for(api.fake)
    monkeypatch.setattr(live_check_cli, "run_check", partial(RUN_CHECK, transport=transport))
    code = main(["api", "check", "--token-file", str(token_file), *output])
    assert code == (0 if case in {"ok", "echo", "cut"} else 1)
    out, err = capsys.readouterr()
    assert "SECRET" not in out + err and str(tmp_path) not in out + err
    assert {request.method for request in api.fake.requests} == {"GET"}
    assert (f"Bearer {TOKEN}" in api.fake.credentials) is (case != "mode")


@pytest.mark.parametrize("kept", range(1, 25))
def test_a_credential_cut_at_any_length_is_redacted(kept):
    report = Report(secrets=[TOKEN])
    text = clean("z" * (80 - kept) + TOKEN)
    assert text.endswith(TOKEN[:kept] + "...")  # what the cut leaves
    report.passed("a", f"kind {text}; role x")
    report.fail("b", "names", "hint", ["z" * (200 - kept) + TOKEN])
    for shown in (report.render(), json.dumps(report.as_dict())):
        assert (TOKEN[:4] in shown) is False
        assert ("[redacted]" in shown) is (kept >= 4)  # fewer characters say nothing
