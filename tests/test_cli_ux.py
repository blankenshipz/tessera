"""The shared CLI style: next steps on usage errors, short errors, quiet scripts, true examples."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tessera_control import cli, cli_ux, compute_vendor_cli, status_cli
from tessera_control.agent_research_review import ReviewError
from tessera_control.store import initialize_state

DOCS = Path(__file__).resolve().parents[1] / "docs"
SECRET = "tok-secret-value-0123456789abcdefghijkl"


def _parsers(parser):
    yield parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _parsers(child)


def _usage_error(argv, capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    return caught.value.code, capsys.readouterr().err


@pytest.fixture
def header(tmp_path):
    path = tmp_path / "owner.header"
    path.write_text(f"Authorization: Bearer {SECRET}\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def closed_url():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.fixture
def control(header):
    """A stub control service: ``replies`` maps a path to (status, body); others answer 404."""
    replies = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the name http.server calls
            status, body = replies.get(self.path.split("?")[0], (404, {"detail": "Not found."}))
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *arguments):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        yield replies, ["--owner-header", str(header), "--control-url", url]
        server.shutdown()
        thread.join()


# --- help ---


def test_every_example_parses_and_every_command_describes_itself():
    seen = 0
    for root in (cli.parser(), compute_vendor_cli._parser()):
        for parser in _parsers(root):
            assert parser.format_help()
            if parser.epilog is None or not parser.epilog.startswith("examples:\n"):
                continue
            for line in parser.epilog.replace("\\\n", " ").splitlines()[1:]:
                assert line in parser.format_help() or "\\\n" in parser.epilog
                words = shlex.split(line)
                words = words[3:] if words[0] == "python" else words[1:]
                if "--help" not in words:
                    root.parse_args(words)
                seen += 1
    assert seen > 30
    top = cli.parser()._subcommands()
    assert all(child.description for child in top.choices.values())
    assert {a.dest for a in top._choices_actions} == set(top.choices)  # each has a help line


@pytest.mark.parametrize("page", ["cli-reference.md", "quickstart.md"])
def test_every_documented_command_parses(page):
    blocks = re.findall(r"^```sh\n(.*?)^```", (DOCS / page).read_text(), re.S | re.M)
    seen = 0
    for line in "".join(blocks).replace("\\\n", " ").splitlines():
        words = shlex.split(line.removeprefix("uv run --locked "), comments=True)
        if words[:1] == ["TESSERA_DEBUG=1"]:
            words = words[1:]
        if words[:1] == ["tessera"]:
            cli.parser().parse_args(words[1:])
            seen += 1
        elif words[:2] == ["python", "-m"]:
            assert words[2] == "tessera_control.compute_vendor_cli"
            compute_vendor_cli._parser().parse_args(words[3:])
            seen += 1
    assert seen >= (25 if page == "cli-reference.md" else 5)


@pytest.mark.parametrize("group", ["campaign", "storage", "db", "workspace", "agent", "data"])
def test_a_group_without_a_command_lists_its_commands(group, capsys):
    code, err = _usage_error([group], capsys)
    assert code == 2 and "arguments are required" in err
    assert (
        "examples:" in err
        and f"hint: choose one of the commands above, then `tessera {group}" in err
    )


def test_a_typo_gets_a_suggestion(capsys):
    code, err = _usage_error(["statsu"], capsys)
    assert code == 2 and "invalid choice" in err and "did you mean `status`?" in err


def test_an_unknown_option_names_the_command_that_was_typed(capsys):
    argv = ["campaign", "get", "--campaign-id", "c", "--owner-header", "h", "--bogus"]
    code, err = _usage_error(argv, capsys)
    assert code == 2 and "tessera campaign get: error: unrecognized arguments: --bogus" in err


def test_a_bad_port_is_one_short_line(capsys):
    code, err = _usage_error(["serve", "--state-dir", "x", "--port", "70000"], capsys)
    assert code == 2 and "from 1 to 65535" in err and len(err) < 6000


# --- errors ---


@pytest.mark.parametrize(
    "command",
    [
        ["migrate"],
        ["serve", "--port", "18765"],
        ["workspace", "verify", "--snapshot-id", "s"],
        ["mcp", "manifest", "--out", "OUT"],
        ["db", "checkpoint"],
        ["storage", "verify-refs"],
    ],
)
def test_a_missing_state_directory_is_a_short_error_with_the_fix(command, tmp_path, capsys):
    command = [str(tmp_path / "m.json") if word == "OUT" else word for word in command]
    expected = 2 if command[0] == "mcp" else 1
    assert cli.main([*command, "--state-dir", str(tmp_path / "absent")]) == expected
    captured = capsys.readouterr()
    assert captured.out == "" and "Traceback" not in captured.err
    assert "tessera init --state-dir" in captured.err


def test_manifest_refuses_an_unusable_out_path(tmp_path, capsys):
    for out in (tmp_path, tmp_path / "absent" / "m.json"):
        assert cli.main(["mcp", "manifest", "--out", str(out)]) == 2
        assert "Cannot write the tool manifest: --out is" in capsys.readouterr().err


def test_control_down_names_the_start_command(header, closed_url, capsys):
    common = ["--owner-header", str(header), "--control-url", closed_url]
    for command in (["modules", "list"], ["campaign", "list", "--project-id", "p"]):
        assert cli.main([*command, *common]) == 1
        error = json.loads(capsys.readouterr().err)
        assert error["kind"] == "refused" and "tessera serve" in error["hint"]


def test_status_says_why_it_is_empty_and_json_stays_json(header, closed_url, capsys):
    argv = ["status", "--project-id", "p", "--owner-header", str(header)]
    argv += ["--control-url", closed_url]
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert "Stuck: unknown" in captured.out and "none found" not in captured.out
    assert "tessera serve" in captured.err
    assert cli.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == "tessera.status.v1"


def test_status_names_a_bad_header_file(tmp_path, capsys):
    argv = ["status", "--project-id", "p", "--owner-header", str(tmp_path / "absent")]
    assert cli.main(argv) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["error"] == "status: Owner header file is unreadable" and "path" in error["hint"]


def test_bad_request_json_names_the_option_and_not_the_value(header, capsys):
    argv = ["data", "propose-ingest", "c", "--request-json", '{"k": hunter2', "--start", "a"]
    assert cli.main([*argv, "--end", "b", "--owner-header", str(header)]) == 2
    err = capsys.readouterr().err
    assert "--request-json is not valid JSON" in err and "hunter2" not in err


def test_storage_warns_about_a_mistyped_state_directory_only(tmp_path, capsys):
    assert cli.main(["storage", "backends", "--state-dir", str(tmp_path / "absent")]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["configured"] is False and "no control database" in captured.err
    initialize_state(tmp_path / "state")
    assert cli.main(["storage", "backends", "--state-dir", str(tmp_path / "state")]) == 0
    assert capsys.readouterr().err == ""  # not a terminal: a success adds nothing


def test_deploy_check_with_nothing_named_says_nothing_was_checked(capsys):
    assert cli.main(["deploy-check"]) == 0
    assert "Nothing was checked" in capsys.readouterr().out
    assert cli.main(["deploy-check", "--format", "json"]) == 0
    json.loads(capsys.readouterr().out)


# --- text and JSON say the same ---


def test_empty_results_are_said_in_text_and_stay_valid_json(control, capsys):
    replies, common = control
    replies["/projects/p/campaigns"] = (200, {"campaigns": []})
    replies["/projects/p/agents"] = (200, {"agents": []})
    replies["/projects/p/agents/a/log"] = (200, {"entries": [], "next_after": 0})

    def out(*argv):
        assert cli.main([*argv, "--project-id", "p", *common]) == 0
        return capsys.readouterr().out

    assert "No active campaigns." in out("status")
    view = json.loads(out("status", "--json"))
    assert view["campaigns"] == [] and view["campaign_list"]["complete"] is True
    assert json.loads(out("campaign", "list")) == {"campaigns": []}
    assert out("agent", "list") == "no agents\n"
    assert out("agent", "log", "a") == out("agent", "log", "a", "--json") == ""


def test_the_agent_log_and_the_campaign_report_have_a_text_and_a_json_form(control, capsys):
    replies, common = control
    entry = {"at": 0, "run_id": "r1", "seq": 3, "line": "started"}
    replies["/projects/p/agents/a/log"] = (200, {"entries": [entry], "next_after": 3})
    report = {"text": "One campaign ran.", "campaigns": 1}
    replies["/campaigns/c/report"] = (200, report)
    log = ["agent", "log", "a", "--project-id", "p", *common]
    assert cli.main(log) == 0
    assert capsys.readouterr().out == "1970-01-01 00:00:00Z r1 #3 started\n"
    assert cli.main([*log, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == entry
    command = ["campaign", "report", "--campaign-id", "c", *common]
    assert cli.main(command) == 0
    assert capsys.readouterr().out == "One campaign ran.\n"
    assert cli.main([*command, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == report


@pytest.mark.parametrize(
    ("status", "hint"),
    [
        (401, "credential was not accepted"),
        (404, "nothing here has that id"),
        (409, "read it again"),
        (422, "rejected a field"),
        (503, "retry"),
    ],
)
def test_a_refusal_is_json_with_a_hint_and_exit_1(status, hint, control, capsys):
    replies, common = control
    body = {"detail": "no"}
    replies["/campaigns/x"] = replies["/data/requests/x"] = (status, body)
    replies["/projects/p/agents/x"] = (status, body)
    for command in (["campaign", "get", "--campaign-id", "x"], ["data", "request", "x"]):
        assert cli.main([*command, *common]) == 1
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"status": status, "body": body}
        assert captured.err.startswith("hint: ") and hint in captured.err
    assert cli.main(["agent", "status", "x", "--project-id", "p", *common]) == 1
    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert captured.out == "" and (error["status"], error["body"]) == (status, body)
    assert hint in error["hint"]


def test_status_for_an_unknown_project_is_incomplete_in_text_and_json(control, capsys):
    argv = ["status", "--project-id", "nope", *control[1]]
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert "could not read campaigns (404)" in captured.out
    assert "nothing here has that id" in captured.err
    assert cli.main([*argv, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["campaign_list"]["complete"] is False
    assert "nothing here has that id" in captured.err


# --- credentials, addresses and local ids ---


@pytest.mark.parametrize(
    ("text", "mode", "message", "fix"),
    [
        (None, 0o600, "unreadable", "check the header file's path"),
        (f"Authorization: Bearer {SECRET}\n", 0o644, "private regular file", "chmod 600"),
        (f"{SECRET}\n", 0o600, "malformed", "Authorization: Bearer TOKEN"),
    ],
)
def test_an_unusable_owner_header_names_the_fix_not_the_token(
    text, mode, message, fix, tmp_path, capsys
):
    path = tmp_path / "h"
    if text is not None:
        path.write_text(text)
        path.chmod(mode)
    authority = ["authority", "issue-reasoning", "--project", "p", "--subject-credential-id", "c"]
    authority += ["--destination", "a", "--provider", "anthropic", "--model", "m"]
    authority += ["--budget-cents", "5", "--expires-in", "3600"]
    for command, code in (
        (["campaign", "list", "--project-id", "p"], 1),
        (["agent", "list", "--project-id", "p"], 1),
        (["data", "connectors"], 1),
        (authority, 1),
        (["status", "--project-id", "p"], 2),
    ):
        assert cli.main([*command, "--owner-header", str(path)]) == code, command
        captured = capsys.readouterr()
        # `authority` first prints the idempotency key a retry must reuse.
        error = json.loads(captured.err.splitlines()[-1])
        assert captured.out == "" and SECRET not in captured.err
        assert message in error["error"] and fix in error["hint"]


def test_a_missing_owner_header_option_is_a_usage_error(capsys):
    code, err = _usage_error(["status", "--project-id", "p"], capsys)
    assert code == 2 and "arguments are required: --owner-header" in err
    assert "hint: run `tessera status --help`" in err


def test_a_remote_control_url_is_refused_with_the_accepted_form(header, capsys):
    argv = ["campaign", "list", "--project-id", "p", "--owner-header", str(header)]
    assert cli.main([*argv, "--control-url", "https://control.example.com"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert "loopback" in error["error"] and "http://127.0.0.1:8765" in error["hint"]


def test_unknown_local_ids_are_short_errors(tmp_path, capsys):
    state = tmp_path / "state"
    initialize_state(state)
    assert cli.main(["workspace", "verify", "--state-dir", str(state), "--snapshot-id", "x"]) == 1
    assert capsys.readouterr().err == "Snapshot was not found.\n"
    assert cli.main(["storage", "reconcile", "--state-dir", str(state), "--profile", "x"]) == 1
    err = capsys.readouterr().err
    assert "storage_profile_unknown" in err and "hint: list the configured profiles" in err


def test_compute_vendor_usage_errors_keep_their_own_exit_code(capsys):
    with pytest.raises(SystemExit) as caught:
        compute_vendor_cli.main(["lst"])
    assert caught.value.code == 64 and "did you mean `list`?" in capsys.readouterr().err


def test_compute_vendor_setup_errors_are_short_and_later_ones_are_not(
    tmp_path, monkeypatch, capsys
):
    argv = ["check", "--config", str(tmp_path / "v.json"), "--vendor", "runpod"]
    denied = PermissionError(13, "Permission denied", SECRET)
    monkeypatch.setattr(compute_vendor_cli, "load_vendors_file", _raiser(denied))
    assert compute_vendor_cli.main(argv) == 1
    err = capsys.readouterr().err
    assert "error: Permission denied\nhint: check that --config" in err and SECRET not in err
    monkeypatch.setattr(compute_vendor_cli, "load_vendors_file", lambda path: {})
    monkeypatch.setattr(compute_vendor_cli, "parse_vendors", _raiser(denied))
    with pytest.raises(PermissionError):
        compute_vendor_cli.main(argv)


def test_the_config_hint_never_raises(tmp_path, monkeypatch):
    path = tmp_path / "v.json"
    path.write_text("{}")
    path.chmod(0o644)
    assert "chmod 600" in compute_vendor_cli._config_hint(str(path))
    monkeypatch.setattr(compute_vendor_cli.Path, "is_file", lambda self: True)
    monkeypatch.setattr(compute_vendor_cli.Path, "stat", _raiser(PermissionError(13, "denied")))
    assert compute_vendor_cli._config_hint(str(path)) is None


# --- the guard ---


def _raiser(error):
    def call(*arguments, **options):
        raise error

    return call


@pytest.mark.parametrize(
    ("error", "code", "text"),
    [
        (FileNotFoundError(2, "No such file or directory", "x.json"), 1, "x.json"),
        (ValueError("bad value"), 1, "bad value"),
        (sqlite3.OperationalError("database is locked"), 1, "another process"),
        (ReviewError("refused"), 1, "refused"),
        (KeyboardInterrupt(), 130, "interrupted"),
        (BrokenPipeError(), 1, ""),
    ],
)
def test_guard_reports_user_errors_briefly(error, code, text, monkeypatch, capsys):
    monkeypatch.delenv(cli_ux.DEBUG_ENV, raising=False)
    monkeypatch.setattr(cli_ux.os, "dup2", lambda *a: None)
    assert cli_ux.guard("tessera x", _raiser(error), expected=(ReviewError,)) == code
    err = capsys.readouterr().err
    assert text in err and "Traceback" not in err


def test_guard_keeps_defects_and_debug_tracebacks(monkeypatch):
    monkeypatch.delenv(cli_ux.DEBUG_ENV, raising=False)
    for defect in (TypeError("defect"), KeyError("defect")):
        with pytest.raises(type(defect)):
            cli_ux.guard("tessera x", _raiser(defect), expected=())
    for value in ("1", "true", "YES", "On"):
        monkeypatch.setenv(cli_ux.DEBUG_ENV, value)
        with pytest.raises(ValueError):
            cli_ux.guard("tessera x", _raiser(ValueError("shown")), expected=())


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_debug_is_off_for_other_values(value, monkeypatch, capsys):
    monkeypatch.setenv(cli_ux.DEBUG_ENV, value)
    assert cli_ux.guard("tessera x", _raiser(ValueError("short")), expected=()) == 1
    assert "tessera x failed: short" in capsys.readouterr().err


def test_debug_keeps_the_interrupt_and_closed_pipe_handling(monkeypatch, capsys):
    monkeypatch.setenv(cli_ux.DEBUG_ENV, "1")
    monkeypatch.setattr(cli_ux.os, "dup2", lambda *a: None)
    assert cli_ux.guard("tessera x", _raiser(KeyboardInterrupt()), expected=()) == 130
    assert cli_ux.guard("tessera x", _raiser(BrokenPipeError()), expected=()) == 1
    assert "Traceback" not in capsys.readouterr().err


def _shell(argv, redirect):
    """Run the real CLI in bash, with ``redirect`` (a redirection or a pipe) after the command."""
    command = shlex.join([sys.executable, "-m", "tessera_control.cli", *argv])
    env = {k: v for k, v in os.environ.items() if k != cli_ux.DEBUG_ENV}
    env["PYTHONPATH"] = str(Path(cli.__file__).resolve().parents[1])
    return subprocess.run(
        ["bash", "-c", f"{command} {redirect}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_closed_stdout_does_not_change_the_exit_code(control, tmp_path):
    replies, common = control
    replies["/projects/p/campaigns"] = (200, {"campaigns": []})
    for argv, code in (
        (["status", "--project-id", "p", *common], 0),
        (["campaign", "list", "--project-id", "p", *common], 0),  # an empty list: has a hint
        (["campaign", "list", "--project-id", "absent", *common], 1),
        (["storage", "verify-refs", "--state-dir", str(tmp_path / "absent")], 1),
    ):
        assert _shell(argv, "").returncode == code, argv
        closed = _shell(argv, ">&-")
        assert closed.returncode == code, (argv, closed.stderr)
        assert closed.stdout == "" and "Traceback" not in closed.stderr


def test_a_closed_stderr_never_puts_a_hint_on_stdout(header, closed_url, tmp_path):
    status = ["status", "--json", "--project-id", "p", "--owner-header", str(header)]
    status += ["--control-url", closed_url]
    plan = ["retention", "plan", "--state-dir", str(tmp_path / "absent")]
    for argv in (status, plan):
        usual = _shell(argv, "")
        assert usual.returncode == 0 and "hint: " in usual.stderr, argv
        closed = _shell(argv, "2>&-")
        assert closed.returncode == 0, (argv, closed.stdout)
        assert json.loads(closed.stdout).keys() == json.loads(usual.stdout).keys()


def test_a_failure_with_a_closed_stderr_keeps_its_exit_code(header, closed_url, tmp_path):
    listing = ["campaign", "list", "--project-id", "p", "--owner-header", str(header)]
    for argv, code in (
        ([*listing, "--control-url", closed_url], 1),
        (["migrate", "--state-dir", str(tmp_path / "absent")], 1),
        (["mcp", "manifest", "--out", str(tmp_path)], 2),
        (["statsu"], 2),
        (["status"], 2),
        (["campaign"], 2),
    ):
        usual = _shell(argv, "")
        assert usual.returncode == code and usual.stderr, argv
        closed = _shell(argv, "2>&-")
        assert closed.returncode == code, (argv, closed.stdout)
        assert closed.stdout == "", argv  # so no message and no traceback either


def test_messages_are_dropped_without_stderr(monkeypatch, capsys):
    monkeypatch.delenv(cli_ux.DEBUG_ENV, raising=False)
    monkeypatch.setattr(sys, "stderr", None)
    cli_ux.print_hint("next")
    assert cli_ux.print_failure("x", ValueError("bad")) == 1
    assert cli_ux.guard("tessera x", _raiser(KeyboardInterrupt()), expected=()) == 130
    assert cli_ux.guard("tessera x", _raiser(ValueError("bad")), expected=()) == 1
    assert capsys.readouterr().out == ""


def test_guard_and_hint_accept_a_missing_stdout(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdout", None)
    cli_ux.interactive_hint("next")
    assert cli_ux.guard("tessera x", lambda: 0, expected=()) == 0
    assert cli_ux.guard("tessera x", _raiser(BrokenPipeError()), expected=()) == 1
    assert capsys.readouterr().err == ""


def test_a_reader_that_leaves_early_causes_no_traceback(control):
    replies, common = control
    # More than a pipe holds, so the command is still writing when `head` exits.
    replies["/projects/p/campaigns"] = (200, {"campaigns": [{"id": "c" * 100}] * 5000})
    argv = ["campaign", "list", "--project-id", "p", *common]
    result = _shell(argv, '| head -c 1; exit "${PIPESTATUS[0]}"')
    assert result.stdout == "{" and result.stderr == ""
    assert result.returncode == 1


def test_debug_turns_the_short_error_of_a_command_into_its_traceback(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_dispatch", _raiser(FileNotFoundError(2, "No such file", "x.json")))
    monkeypatch.delenv(cli_ux.DEBUG_ENV, raising=False)
    argv = ["mcp", "manifest", "--out", "m.json"]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith("tessera mcp failed: No such file: x.json\nhint: ")
    assert "Traceback" not in err
    monkeypatch.setenv(cli_ux.DEBUG_ENV, "1")
    with pytest.raises(FileNotFoundError):
        cli.main(argv)


def test_an_explained_error_is_the_same_with_debug(tmp_path, monkeypatch, capsys):
    argv = ["migrate", "--state-dir", str(tmp_path / "absent")]
    monkeypatch.delenv(cli_ux.DEBUG_ENV, raising=False)
    assert cli.main(argv) == 1
    plain = capsys.readouterr().err
    monkeypatch.setenv(cli_ux.DEBUG_ENV, "1")
    assert cli.main(argv) == 1
    assert capsys.readouterr().err == plain


def test_serve_exits_78_when_the_runtime_owner_cannot_start(tmp_path, monkeypatch, capsys):
    from tessera_control import runtime_composition

    monkeypatch.setattr(runtime_composition, "load_runtime_owner", _raiser(RuntimeError(SECRET)))
    argv = ["serve", "--state-dir", str(tmp_path / "s"), "--port", "18765"]
    argv += ["--runtime-owner-config", "owner.json", "--runtime-owner-sha256", "0" * 64]
    assert cli.main(argv) == 78
    err = capsys.readouterr().err
    assert "serve runtime owner configuration blocked" in err and SECRET not in err


def test_a_validation_error_names_fields_without_their_values():
    from tessera_control.campaign_models import CancelCampaign

    with pytest.raises(ValueError) as caught:
        CancelCampaign(expected_revision=SECRET, reason="r")
    text = cli_ux.describe_error(caught.value)
    assert "expected_revision" in text and SECRET not in text


def test_interactive_hint_needs_a_terminal(monkeypatch, capsys):
    cli_ux.interactive_hint("next")
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(cli_ux.sys.stdout, "isatty", lambda: True, raising=False)
    cli_ux.interactive_hint("next")
    assert capsys.readouterr().err == "hint: next\n"


def test_empty_catalog_and_empty_project_name_a_next_step(capsys):
    compute_vendor_cli._show_offers((), False)
    assert re.match(r"0 offer\(s\): .*--tier", capsys.readouterr().out)
    view = {"campaigns": [], "campaign_list": {"complete": True}}
    assert "tessera campaign submit" in status_cli.render_text(view)
