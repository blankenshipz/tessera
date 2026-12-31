"""``tessera-mcp`` start options (rule S1) and the 2026-12-21 MCP audit's P2 fixes.

Unit tests: mock transports, temporary files and in-process fakes only.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
from test_enroll_local_mcp import FakeHTTP, args, helper  # noqa: E402, F401

from tessera_mcp import client as client_module  # noqa: E402
from tessera_mcp import runtime_admission as admission  # noqa: E402
from tessera_mcp import runtime_binding_client as binding  # noqa: E402
from tessera_mcp import runtime_setup as setup  # noqa: E402
from tessera_mcp import server as srv  # noqa: E402
from tessera_mcp import steering_running_check as running  # noqa: E402
from tessera_mcp import steering_smoke as smoke  # noqa: E402
from tessera_mcp.client import ControlClient, ControlError  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture(autouse=True)
def _restore_logging():
    """main() disables logging for the whole process; later tests still need theirs."""
    previous = logging.root.manager.disable
    yield
    logging.disable(previous)


def _script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _control(tmp_path, handler):
    reference = tmp_path / "token"
    reference.write_text("synthetic-agent-token")
    reference.chmod(0o600)
    return ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )


def _call(server, tool, **arguments):
    result = asyncio.run(server.call_tool(tool, arguments))
    return result[1] if isinstance(result, tuple) else result


# -- S1: the owner seat is talk-only -----------------------------------------------------------

MIXED = [
    ["--campaign-tools"],
    ["--approval-tool"],
    ["--provider-registration-tools"],
    ["--review-decision-tool"],
    ["--person-enrollment-tool"],
    ["--licence-policy-revoke-tool"],
    ["--model-spend-resolve-tool"],
    ["--reasoning-grant-tool"],
    ["--storage-retention-tool"],
    ["--provider-trust-tools"],
    ["--model-spend-tools"],
    ["--agent-loop-marker", "/tmp/marker"],
]


@pytest.fixture
def started(tmp_path, monkeypatch):
    """What main() would serve: the keyword arguments of each server it built."""
    reference = tmp_path / "seat.token"
    reference.write_text("synthetic-token")
    reference.chmod(0o600)
    monkeypatch.setenv("TESSERA_CONTROL_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("TESSERA_AGENT_TOKEN_FILE", str(reference))
    monkeypatch.setenv("TESSERA_PROJECT_ID", "proj1")
    monkeypatch.setenv("TESSERA_AGENT_DESTINATION", "dest")
    built: list[dict] = []
    monkeypatch.setattr(
        srv,
        "create_server",
        lambda client, **flags: built.append(flags) or SimpleNamespace(run=lambda transport: None),
    )
    monkeypatch.setattr(srv, "_live_actions", lambda client: frozenset())
    return built


@pytest.mark.parametrize("other", MIXED, ids=lambda other: other[0])
@pytest.mark.parametrize("talk_first", [True, False])
def test_the_talk_seat_refuses_every_other_tool_option(started, capsys, other, talk_first):
    talk = ["--agent-talk-tools"]
    with pytest.raises(SystemExit) as stopped:
        srv.main(talk + other if talk_first else other + talk)
    assert stopped.value.code == 2 and started == []
    said = capsys.readouterr()
    assert said.out == "" and f"cannot be combined with {other[0]}" in said.err
    assert "S1" in said.err


def test_an_abbreviated_option_does_not_slip_through(started):
    with pytest.raises(SystemExit) as stopped:
        srv.main(["--agent-talk", "--appro"])
    assert stopped.value.code == 2 and started == []


def test_the_refusal_names_every_mixed_option(started, capsys):
    with pytest.raises(SystemExit):
        srv.main(["--agent-talk-tools", "--campaign-tools", "--approval-tool"])
    assert "--approval-tool, --campaign-tools" in capsys.readouterr().err


def test_the_mixed_list_covers_every_option_the_server_has(capsys):
    """A new option must be added here; the server refuses it with the talk tools either way."""
    with pytest.raises(SystemExit):
        srv.main(["--help"])
    text = capsys.readouterr().out
    offered = {word.strip(",[]") for word in text.split() if word.strip(",[]").startswith("--")}
    offered = {name for name in offered if not name.startswith("--no-")}
    known = {option[0] for option in MIXED}
    # The loop's two files are refused without --agent-loop-marker, which is in the list.
    assert offered - known == {
        "--help", "--agent-talk-tools", "--agent-loop-ledger", "--agent-run-store"
    }  # fmt: skip


@pytest.mark.parametrize("argv", [[], ["--no-campaign-tools"], ["--no-model-spend-tools"]])
def test_the_talk_seat_alone_or_with_a_group_turned_off_starts(started, argv):
    assert srv.main(["--agent-talk-tools", *argv]) == 0
    assert started == [{"campaign_tools": False, "agent_talk_tools": True}]


def test_other_combinations_still_start(started):
    assert srv.main(["--approval-tool", "--campaign-tools"]) == 0
    assert started[0]["approval_tool"] is True and started[0]["campaign_tools"] is True


def test_a_real_process_exits_2_and_writes_nothing_to_stdout(tmp_path):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-m", "tessera_mcp.server", "--agent-talk-tools", "--approval-tool"],
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 2 and done.stdout == "" and "talk-only" in done.stderr


# -- 1: help text ------------------------------------------------------------------------------


def test_the_owner_tool_help_says_the_always_on_tools_stay(capsys):
    with pytest.raises(SystemExit):
        srv.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "exposes no other tools" not in text
    for option, flag in (
        ("--person-enrollment-tool register", "person_enrollment_tool"),
        ("--licence-policy-revoke-tool register", "licence_policy_revoke_tool"),
    ):
        section = text[text.index(option) :][:600]
        assert "always-on tools" in section
        stub = ControlClient(SimpleNamespace(project_id="p"))
        names = {t.name for t in asyncio.run(srv.create_server(stub, **{flag: True}).list_tools())}
        assert "tessera_status" in names  # what the text now says


# -- 2: wave receipts --------------------------------------------------------------------------


def test_one_campaigns_unexpected_error_keeps_every_other_result(tmp_path):
    calls = []

    def handler(request):
        campaign = request.url.path.split("/")[2]
        calls.append(campaign)
        if campaign == "c2":
            return httpx.Response(200, json=["protected-secret-marker"])  # not a campaign object
        if request.url.path.endswith("/receipt"):
            return httpx.Response(200, json={"receipt": campaign})
        if request.url.path.endswith("/gate-decisions"):
            return httpx.Response(200, json={"gate_decisions": []})
        return httpx.Response(200, json={"status": "succeeded"})

    control = _control(tmp_path, handler)
    real, lost = control.config.token, []

    def token():  # the credential file is replaced badly while c4's receipt is read
        if calls.count("c4") == 1 and not lost:
            lost.append(1)
            raise ValueError("Agent credential reference is unavailable")
        return real()

    object.__setattr__(control, "config", SimpleNamespace(**_config_fields(control), token=token))
    server = srv.create_server(control, campaign_tools=True)
    ids = ["c1", "c2", "c3", "c4", "c5"]
    waves = _call(server, "tessera_campaign_wave_receipts", campaign_ids=ids)["waves"]
    assert [wave["campaign_id"] for wave in waves] == ids  # in the order given
    by_id = {wave["campaign_id"]: wave for wave in waves}
    assert by_id["c2"]["error"] == "The read failed (AttributeError)"
    assert "protected-secret-marker" not in json.dumps(waves)
    errors = [w for w in waves if "credential reference is unavailable" in json.dumps(w)]
    assert len(errors) == len(lost) == 1
    complete = [w for w in waves if "error" not in w and "gate_decisions_error" not in w]
    assert len(complete) == 3
    assert all(w["receipt"] == {"receipt": w["campaign_id"]} for w in complete)


def _config_fields(control):
    config = control.config
    return {
        name: getattr(config, name) for name in ("endpoint", "project_id", "destination", "ca_file")
    }


def test_wave_reads_run_a_few_at_a_time(tmp_path):
    open_now, most = 0, 0

    async def handler(request):
        nonlocal open_now, most
        open_now += 1
        most = max(most, open_now)
        await asyncio.sleep(0.01)
        open_now -= 1
        return httpx.Response(200, json={"status": "running"})

    server = srv.create_server(_control(tmp_path, handler), campaign_tools=True)
    ids = [f"c{n}" for n in range(20)]
    waves = _call(server, "tessera_campaign_wave_receipts", campaign_ids=ids)["waves"]
    assert [w["campaign_id"] for w in waves] == ids and all("error" not in w for w in waves)
    assert 1 < most <= srv.WAVE_READS_AT_ONCE


# -- 3: refusal bodies -------------------------------------------------------------------------


def test_a_refusal_longer_than_8_kib_keeps_its_code(tmp_path):
    body = {"detail": "x" * 60_000, "code": "cursor_moved"}
    control = _control(tmp_path, lambda request: httpx.Response(409, json=body))
    with pytest.raises(ControlError, match="cursor_moved"):
        asyncio.run(control.data_connectors())


def test_an_outside_delegation_refusal_relays_only_reasons_that_are_codes(tmp_path):
    body = {
        "detail": "x" * 20_000,
        "outside_delegation": True,
        "reasons": ["cap_exceeded", "y" * 5000],
    }
    control = _control(tmp_path, lambda request: httpx.Response(409, json=body))
    with pytest.raises(client_module.OutsideDelegation) as caught:
        asyncio.run(control.delegated_approve_campaign("c", "d", 1, "e" * 64, "k"))
    assert caught.value.reasons == ["cap_exceeded"]  # the other one is no code


def test_a_refusal_body_is_read_only_up_to_its_bound(tmp_path):
    sent = []

    async def endless():
        while True:
            sent.append(1)
            yield b"x" * 65536

    control = _control(tmp_path, lambda request: httpx.Response(409, content=endless()))
    with pytest.raises(ControlError, match="HTTP 409"):
        asyncio.run(control.data_connectors())
    assert len(sent) <= client_module.MAX_REFUSAL_BYTES // 65536 + 2


# -- 4: the score compute ----------------------------------------------------------------------


@pytest.fixture
def scores(tmp_path):
    def make(handler):
        return srv.create_server(
            _control(tmp_path, handler), experiment_actions=frozenset({"experiments:read"})
        )

    return make


def _raise(kind):
    def handler(request):
        raise kind("secret-detail", request=request)

    return handler


def test_the_score_compute_is_not_marked_read_only_and_says_a_retry_counts(scores):
    tools = {t.name: t for t in asyncio.run(scores(_raise(httpx.ReadError)).list_tools())}
    compute = tools["tessera_attempt_score_compute"]
    assert compute.annotations.readOnlyHint is False
    assert compute.annotations.idempotentHint is False
    assert "a retry counts as a second look" in " ".join(compute.description.split())
    assert tools["tessera_attempt_score_computes_list"].annotations.readOnlyHint is True


@pytest.mark.parametrize(
    "handler", [_raise(httpx.ReadTimeout), lambda r: httpx.Response(502), lambda r: httpx.Response(
        200, content=b"not json")],
)  # fmt: skip
def test_a_lost_gate_compute_warns_that_a_retry_counts(scores, handler):
    server = scores(handler)
    with pytest.raises(ToolError, match="retry counts as a second look") as caught:
        _call(server, "tessera_attempt_score_compute", program_id="p", periods=[])
    assert "secret-detail" not in str(caught.value)
    # A diagnostic compute writes nothing, so it keeps the ordinary text.
    with pytest.raises(ToolError) as plain:
        _call(
            server, "tessera_attempt_score_compute", program_id="p", periods=[], role="diagnostic"
        )
    assert "second look" not in str(plain.value)


@pytest.mark.parametrize("handler", [_raise(httpx.ConnectError), lambda r: httpx.Response(422)])
def test_a_gate_compute_that_was_not_recorded_does_not_warn(scores, handler):
    with pytest.raises(ToolError) as caught:
        _call(scores(handler), "tessera_attempt_score_compute", program_id="p", periods=[])
    assert "second look" not in str(caught.value)


# -- 5 to 7: enrollment ------------------------------------------------------------------------


def _enroll_main(monkeypatch, tmp_path, error):
    def fail(*_):
        raise error

    monkeypatch.setattr(helper, "enroll", fail)
    argv = ["--owner-header", str(tmp_path / "o"), "--private-dir", str(tmp_path / "p")]
    return helper.main([*argv, "--create-project", "Local", "--destination", "local"])


def test_the_enrollment_error_is_shown_and_any_other_text_is_not(monkeypatch, tmp_path, capsys):
    seen = []
    for text in ("Name already exists; explicitly select --project-id", "Enrollment expired; x"):
        assert _enroll_main(monkeypatch, tmp_path, helper.EnrollmentError(text)) == 1
        seen.append(capsys.readouterr().err)
        assert f"Reason: {text}" in seen[-1] and "Retain private state" in seen[-1]
    assert seen[0] != seen[1]
    for error in (ValueError("secret-value"), FileExistsError(17, "x", "/private/secret-value")):
        assert _enroll_main(monkeypatch, tmp_path, error) == 1
        assert "secret-value" not in capsys.readouterr().err


BASE_SCOPES = ["context:read", "proposal:read", "notebook:read"]
SCOPE_FLAGS = {
    "allow_data": ["data:read"],
    "allow_data_proposals": ["data:read", "data:propose"],
    "allow_experiments": ["experiments:read"],
    "allow_experiment_proposals": ["experiments:read", "experiments:propose"],
    "allow_modules": ["modules:read"],
    "allow_module_proposals": ["modules:read", "modules:propose"],
    "allow_authority": ["authority:request", "authority:consume"],
    "allow_observations": ["observation:create"],
    "allow_review_requests": ["review:request"],
    "allow_model_spend": ["model_spend:read"],
    "allow_model_spend_record": ["model_spend:read", "model_spend:record"],
    "allow_provider_trust": ["provider_trust:read"],
}


def _enrolled(arguments):
    fake = FakeHTTP()
    helper.enroll(arguments, fake.factory)  # FakeHTTP validates the real CreateCredential model
    return json.loads(fake.calls[-1][2])["external_agent"]["actions"]


@pytest.mark.parametrize("flag", sorted(SCOPE_FLAGS))
def test_each_scope_flag_adds_exactly_its_actions(args, flag):  # noqa: F811
    setattr(args, flag, True)
    assert _enrolled(args) == [*BASE_SCOPES, *SCOPE_FLAGS[flag]]


def test_every_scope_flag_together_has_no_duplicate_and_no_decision_scope(args):  # noqa: F811
    assert set(helper.SCOPE_OPTIONS) == set(SCOPE_FLAGS)
    for flag in SCOPE_FLAGS:
        setattr(args, flag, True)
    actions = _enrolled(args)
    assert len(actions) == len(set(actions))
    assert not [action for action in actions if action.endswith("decide_delegated")]


def test_the_scope_flags_reach_enroll_from_the_command_line(monkeypatch, tmp_path, capsys):
    given = []
    monkeypatch.setattr(helper, "enroll", lambda arguments: given.append(arguments) or {})
    argv = ["--owner-header", str(tmp_path), "--private-dir", str(tmp_path), "--project-id", "p"]
    flags = ["--" + flag.replace("_", "-") for flag in SCOPE_FLAGS]
    assert helper.main([*argv, "--destination", "d", *flags]) == 0
    assert all(getattr(given[0], flag) is True for flag in SCOPE_FLAGS)


class Killed(BaseException):
    """Stands in for a kill: no ``except Exception`` handler sees it."""


@pytest.mark.parametrize("name", sorted(helper.STATE_FILES))
@pytest.mark.parametrize("linked", [False, True])
def test_a_kill_during_any_private_write_can_be_resumed(args, monkeypatch, name, linked):  # noqa: F811
    """Killed with the temporary file written, or just linked: nothing gets to clean up."""
    fake = FakeHTTP()
    real_link, real_unlink = os.link, os.unlink

    def link(source, target, **kwargs):
        if target == name:
            if linked:
                real_link(source, target, **kwargs)
            monkeypatch.setattr(helper.os, "unlink", lambda *a, **k: None)
            raise Killed()
        real_link(source, target, **kwargs)

    monkeypatch.setattr(helper.os, "link", link)
    with pytest.raises(Killed):
        helper.enroll(args, fake.factory)
    monkeypatch.setattr(helper.os, "link", real_link)
    monkeypatch.setattr(helper.os, "unlink", real_unlink)
    left = os.listdir(args.private_dir)
    assert [entry for entry in left if entry.endswith(".tmp")]
    assert (name in left) is linked  # whole, or absent; never partial
    args.resume = True
    if name == "intent.json" and not linked:
        with pytest.raises(helper.EnrollmentError, match="nothing was sent"):
            helper.enroll(args, fake.factory)
        assert fake.calls == []
        return
    result = helper.enroll(args, fake.factory)
    assert Path(result["token_file"]).stat().st_nlink == 1
    assert set(os.listdir(args.private_dir)) == helper.STATE_FILES
    for path in {call[1] for call in fake.calls if call[0] == "POST"}:
        sent = [call for call in fake.calls if call[1] == path]
        assert all(call == sent[0] for call in sent)  # exact replays only


def test_a_file_that_only_looks_temporary_still_needs_reconciliation(args):  # noqa: F811
    fake = FakeHTTP()
    helper.enroll(args, fake.factory)
    stranger = args.private_dir / (".notes.json." + "0" * 16 + ".tmp")
    stranger.write_text("not ours")
    args.resume = True
    with pytest.raises(helper.EnrollmentError, match="Unexpected"):
        helper.enroll(args, fake.factory)
    assert stranger.exists()


def _write_enrollment(path, value):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        helper.write_private(path.name, json.dumps(value).encode(), directory)
    finally:
        os.close(directory)


@pytest.mark.parametrize(
    "module,write", [(helper, _write_enrollment), (setup, setup.write_private)],
    ids=["enroll", "setup"],
)  # fmt: skip
def test_a_private_write_is_whole_exclusive_and_leaves_no_temporary(
    tmp_path, monkeypatch, module, write
):
    root = tmp_path.resolve()
    target = root / "profile.json"
    write(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert target.stat().st_mode & 0o777 == 0o600 and target.stat().st_nlink == 1
    with pytest.raises(FileExistsError):
        write(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 1}
    dangling = root / "dangling.json"
    dangling.symlink_to(root / "elsewhere")
    with pytest.raises((FileExistsError, setup.SetupDenied)):
        write(dangling, {"a": 3})
    assert not (root / "elsewhere").exists()

    def full(_fd):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(module.os, "fsync", full)
        with pytest.raises(OSError):
            write(root / "other.json", {"a": 1})
    assert sorted(p.name for p in root.iterdir()) == ["dangling.json", "profile.json"]


# -- 8: the steering checks --------------------------------------------------------------------


def _live_args(tmp_path, module, *extra):
    files = []
    for name in ("agent", "person"):
        path = tmp_path / f"{name}.token"
        path.write_text("secret-live-token")
        path.chmod(0o600)
        files += [f"--{name}-token-file", str(path)]
    return [
        "--execute", "--confirm", module.CONFIRM_PHRASE, "--control-url", "https://control.example",
        "--project-id", "p", "--destination", "d", "--image", "img@sha256:" + "a" * 64,
        *files, *extra,
    ]  # fmt: skip


class FakeBench:
    """Answers the steps up to a chosen tool, which then fails."""

    def __init__(self, fails_at, error, status="submitted", cancel_error=None):
        self.fails_at, self.error, self.status = fails_at, error, status
        self.cancel_error, self.cancels = cancel_error, []

    def __call__(self, tool, **arguments):
        cleanup = arguments.get("reason", "").startswith("check failed")
        if tool == self.fails_at and not cleanup:
            raise self.error
        if tool == "tessera_cancel_campaign":
            self.cancels.append(arguments)
            if self.cancel_error:
                raise self.cancel_error
            return {"status": "cancel_requested"}
        if tool == "tessera_list_snapshots":
            return {"snapshots": [{"id": "s", "digest": "d", "data_class": "public"}]}
        if tool == "tessera_get_campaign":
            return {"status": self.status, "revision": 3, "spec_digest": "d", "approval": None}
        return {"id": "camp_1", "status": "submitted", "spec_digest": "d", "revision": 1}


def _fail(monkeypatch, tmp_path, module, bench, capsys, *extra):
    monkeypatch.setattr(smoke, "_build_caller", lambda *a, **k: bench)
    assert module.main(_live_args(tmp_path, module, *extra)) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "secret" not in captured.err and "Traceback" not in captured.err
    return json.loads(captured.err)


BOTH_CHECKS = pytest.mark.parametrize("module", [smoke, running], ids=["smoke", "running"])


@BOTH_CHECKS
def test_an_unexpected_error_midway_names_the_campaign_and_cancels_it(
    tmp_path, monkeypatch, capsys, module
):
    bench = FakeBench("tessera_approve_campaign", RuntimeError("secret-detail"))
    failed = _fail(monkeypatch, tmp_path, module, bench, capsys)
    assert failed["ok"] is False and failed["campaign_id"] == "camp_1"
    assert failed["cleanup"] == "cancel_requested" and "submit" in failed["completed_steps"]
    (cancel,) = bench.cancels
    assert cancel["campaign_id"] == "camp_1" and cancel["expected_revision"] == 3


@BOTH_CHECKS
@pytest.mark.parametrize("error", [KeyboardInterrupt(), OSError("secret-path")])
def test_an_interrupt_or_a_crash_still_cleans_up(tmp_path, monkeypatch, capsys, module, error):
    class Late(FakeBench):
        reads = 0

        def __call__(self, tool, **arguments):
            if tool == "tessera_get_campaign":
                self.reads += 1
                if self.reads == 1:
                    raise error
            return super().__call__(tool, **arguments)

    bench = Late(None, None)
    failed = _fail(monkeypatch, tmp_path, module, bench, capsys)
    assert type(error).__name__ in failed["failed"] and failed["cleanup"] == "cancel_requested"


def test_a_failed_cancel_is_reported_and_never_hides_the_first_failure(
    tmp_path, monkeypatch, capsys
):
    bench = FakeBench(
        "tessera_approve_campaign", RuntimeError("secret"), cancel_error=ControlError("HTTP 503")
    )
    failed = _fail(monkeypatch, tmp_path, smoke, bench, capsys)
    assert "RuntimeError" in failed["failed"] and failed["campaign_id"] == "camp_1"
    assert "cancel_failed" in failed["cleanup"] and "HTTP 503" in failed["cleanup"]
    assert len(bench.cancels) == 2


def test_a_finished_campaign_is_not_cancelled():
    bench = FakeBench(None, None, status="succeeded")
    assert smoke.cancel_left_over(bench, "camp_1") == "already_succeeded" and bench.cancels == []


@BOTH_CHECKS
def test_a_lost_submit_says_a_campaign_may_exist_and_a_refused_one_does_not(
    tmp_path, monkeypatch, capsys, module
):
    lost = ToolError("wrapped")
    lost.__cause__ = client_module.ControlOutcomeUnknown("smoke-submit-1")
    bench = FakeBench("tessera_submit_campaign", lost)
    failed = _fail(monkeypatch, tmp_path, module, bench, capsys)
    assert failed["campaign_id"] is None and failed["cleanup"].startswith("unknown")
    assert failed["submit_idempotency_key"].startswith("smoke-submit-")
    refused = FakeBench("tessera_submit_campaign", ControlError("denied (HTTP 403)"))
    failed = _fail(monkeypatch, tmp_path, module, refused, capsys)
    assert "HTTP 403" in failed["failed"] and "submit_idempotency_key" not in failed
    assert failed["cleanup"] == "not_needed_no_campaign_known"


@BOTH_CHECKS
def test_an_unusable_receipt_file_is_refused_before_anything_runs(tmp_path, monkeypatch, module):
    monkeypatch.setattr(smoke, "_build_caller", lambda *a, **k: pytest.fail("nothing may run"))
    used = tmp_path / "used.json"
    used.write_text("earlier evidence")
    with pytest.raises(SystemExit, match="already exists; nothing was run"):
        module.main(_live_args(tmp_path, module, "--receipt-file", str(used)))
    assert used.read_text() == "earlier evidence"
    with pytest.raises(SystemExit, match="directory does not exist"):
        module.main(_live_args(tmp_path, module, "--receipt-file", str(tmp_path / "no" / "r.json")))


# -- 9 and 10: acceptance scripts --------------------------------------------------------------


@pytest.mark.parametrize("content", ["[]", "{}", "null", '""'])
def test_a_scenario_without_steps_fails_and_never_becomes_a_probe(
    tmp_path, monkeypatch, capsys, content
):
    script = _script("check_mcp_full_workflow")
    monkeypatch.setattr(script, "run", lambda scenario: pytest.fail("nothing may run"))
    path = tmp_path / "scenario.json"
    path.write_text(content)
    monkeypatch.setattr(sys, "argv", ["check", "--scenario", str(path)])
    assert script.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "no steps" in captured.err


def test_bench_cleanup_attempts_every_revocation_and_removes_the_token(tmp_path):
    script = _script("check_mcp_bench")
    token, tried = tmp_path / "agent-token", []
    token.write_text("t")

    async def revoke(credential_id):
        tried.append(credential_id)
        if credential_id != "b":
            raise AssertionError("secret-response")

    failures = asyncio.run(script.cleanup(["a", "b", "c"], revoke, token))
    assert tried == ["a", "b", "c"] and not token.exists()
    assert len(failures) == 2 and "credential a" in failures[0] and "credential c" in failures[1]
    assert "secret-response" not in "".join(failures)
    assert asyncio.run(script.cleanup(["b"], revoke, token)) == []  # already removed: fine


# -- 11 to 13: runtime clients and ledger ------------------------------------------------------


def _binding_client(**extra):
    return binding.RuntimeBindingClient(
        origin="https://control.example",
        audience="control",
        credential_reference=lambda: "synthetic",
        destination="d",
        **extra,
    )


def test_the_runtime_clients_ignore_proxy_environment(tmp_path, monkeypatch):
    made = []
    real = httpx.Client

    def recorded(**kwargs):
        made.append(kwargs)
        return real(**{k: v for k, v in kwargs.items() if k != "verify"})

    monkeypatch.setattr(httpx, "Client", recorded)
    _binding_client().close()
    capability = SimpleNamespace(assert_current=lambda: None)
    profile = SimpleNamespace(ca_file="ca", project_id="p", enrollment_request=None)
    monkeypatch.setattr(setup, "load_json", lambda *a: profile)
    monkeypatch.setattr(setup, "validate_profile", lambda *a: None)
    monkeypatch.setattr(setup, "installed_owner", lambda *a: capability)
    monkeypatch.setattr(setup, "exact_file", lambda *a, **k: b"")
    monkeypatch.setattr(setup.ssl, "create_default_context", lambda **k: None)
    with pytest.raises(setup.SetupDenied):
        setup.run(Namespace(profile="x", command="enroll", key="k"))
    assert [kwargs["trust_env"] for kwargs in made] == [False, False]


def _endless(sent):
    def body():
        while True:
            sent.append(1)
            yield b"x" * 16384

    return httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body()))
    )


def test_an_oversized_binding_reply_stops_being_read_at_the_cap():
    sent = []
    client = _binding_client(http=_endless(sent))
    with pytest.raises(binding.BindingUnavailable, match="denied_or_uncertain"):
        client.financial("ref")
    assert len(sent) <= binding.MAX_REPLY_BYTES // 16384 + 2


def test_an_oversized_setup_reply_stops_being_read_at_the_cap(monkeypatch):
    sent = []
    monkeypatch.setattr(setup, "credential", lambda path: "synthetic")
    profile = SimpleNamespace(
        publisher_credential_file="f",
        audience="control",
        destination="d",
        origin="https://c.example",
    )
    with pytest.raises(setup.SetupDenied, match="reply_uncertain"):
        setup.request(_endless(sent), profile, "GET", "/runtime-operations/x", None)
    assert len(sent) <= binding.MAX_REPLY_BYTES // 16384 + 2


@pytest.fixture
def ledger(tmp_path):
    found = admission.AdmissionLedger(tmp_path.resolve() / "ledger")
    found.db.execute("PRAGMA busy_timeout=0")
    yield found
    found.close()


def _ledger_file(tmp_path):
    return tmp_path.resolve() / "ledger" / "admission-v2.sqlite3"


def test_a_locked_ledger_denies_with_a_code_and_admits_nothing(tmp_path, ledger):
    ledger.claim("n0", "t0", "s0")
    other = sqlite3.connect(_ledger_file(tmp_path), isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    for write in (lambda: ledger.claim("n1", "t1", "s1"), lambda: ledger.finish("n0", "validated")):
        with pytest.raises(admission.AdmissionDenied) as caught:
            write()
        assert str(caught.value) == "admission_ledger_busy"
        assert caught.value.__cause__ is None and not ledger.db.in_transaction
    other.execute("ROLLBACK")
    assert other.execute("SELECT nonce, state FROM tickets").fetchall() == [("n0", "pending")]
    other.close()
    ledger.claim("n1", "t1", "s1")  # usable again once the lock is gone
    with pytest.raises(admission.AdmissionDenied, match="nonce_or_ticket_replayed"):
        ledger.claim("n1", "t2", "s2")


def test_opening_a_locked_or_damaged_ledger_denies_with_a_code(tmp_path, monkeypatch, ledger):
    real = sqlite3.connect
    monkeypatch.setattr(admission.sqlite3, "connect", lambda path: real(path, timeout=0))
    other = real(_ledger_file(tmp_path), isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    with pytest.raises(admission.AdmissionDenied, match="^admission_ledger_busy$"):
        admission.AdmissionLedger(tmp_path.resolve() / "ledger")
    other.close()
    damaged = tmp_path.resolve() / "damaged"
    damaged.mkdir(mode=0o700)
    (damaged / "admission-v2.sqlite3").write_bytes(b"not a database, not a database" * 100)
    with pytest.raises(admission.AdmissionDenied, match="^admission_ledger_unavailable$"):
        admission.AdmissionLedger(damaged)


@pytest.mark.parametrize(
    "error,raised",
    [
        (KeyboardInterrupt, KeyboardInterrupt),
        (asyncio.CancelledError, asyncio.CancelledError),
        (GeneratorExit, GeneratorExit),
        (RuntimeError, binding.BindingUnavailable),
    ],
)
def test_the_held_writer_transaction_is_rolled_back_on_any_exit(
    tmp_path, monkeypatch, error, raised
):
    monkeypatch.setattr(binding._HeldInvocationLease, "assert_current", lambda self: None)
    claim = binding.RuntimeClaimReceipt.model_construct(delivery="first-claim", state="claimed")
    db = sqlite3.connect(tmp_path / "issuer.sqlite3")
    db.execute("CREATE TABLE effects (n INTEGER)")
    gate = binding.SQLiteInvocationGate(connection=db, validate_owned_claim=lambda claim: None)

    def interrupted(lease):
        db.execute("INSERT INTO effects VALUES (1)")
        raise error()

    with pytest.raises(raised):
        gate.run(claim, interrupted)
    assert not db.in_transaction
    assert db.execute("SELECT COUNT(*) FROM effects").fetchone() == (0,)
    db.execute("BEGIN IMMEDIATE")  # the writer lock is free again
    db.close()
