"""``tessera agent-run`` for a person: expected errors are one JSON object on stderr (never a
traceback), and list/show/stop/answer say what state a run is in and what to do next."""

from __future__ import annotations

import json
import shlex

import pytest
from agent_loop_support import ALL_TOOLS, Harness, limits, submit

from tessera_agent import agent_run_cli
from tessera_agent.agent_loop import AgentLoop
from tessera_control.cli import main

ASK = {"name": "ask_owner", "arguments": {"question": "Proceed?"}}
ASKING = [{"tool_calls": [ASK]}, {"text": "Done."}]
MANIFEST = {
    "manifest_version": 2,
    "module": "example",
    "tools": [
        {
            "name": "example_read",
            "method": "GET",
            "path": "/example/read",
            "permission": "read",
            "loop_callable": True,
            "input_schema": {"type": "object"},
            "mutates": False,
            "idempotent": True,
            "idempotency_key_required": False,
            "refusal_codes": ["invalid"],
        }
    ],
}
SECRET = "sk-planted-secret-value"


@pytest.fixture
def cli(capsys):
    def call(*argv):
        code = main(["agent-run", *map(str, argv)])
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        out = [json.loads(line) for line in captured.out.splitlines() if line]
        return code, out, captured.err

    return call


@pytest.fixture
def state(tmp_path):
    directory = tmp_path / "runs"
    directory.mkdir(mode=0o700)
    return directory


def _write(path, document):
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return path


@pytest.fixture
def script(tmp_path):
    return _write(tmp_path / "script.json", ASKING)


def _start(cli, state, script, run_id="run-1", *extra, goal="Look."):
    return cli(
        "start", "--state-dir", state, run_id, "--fake-script", script, "--goal", goal,
        "--tool", "ask_owner", *extra,
    )  # fmt: skip


def _refused(result, code):
    status, _, err = result
    assert status == 1
    (line,) = err.splitlines()
    found = json.loads(line)
    assert set(found) == {"error", "code", "hint"} and all(found.values())
    assert found["code"] == code
    assert SECRET not in err
    return found


# -- the error boundary -----------------------------------------------------------------------


def test_a_missing_script(cli, state, tmp_path):
    found = _refused(_start(cli, state, tmp_path / "nope.json"), "script_unreadable")
    assert "nope.json" in found["error"]


@pytest.mark.parametrize(
    "content,code",
    [
        (f"{{{SECRET}", "script_not_json"),
        ("[" * 100_000, "script_not_json"),
        ({"nope": SECRET}, "script_invalid"),
        (7, "script_invalid"),
        ([SECRET], "script_invalid"),
        ([{}], "script_invalid"),
        ([{"text": 5}], "script_invalid"),
        ([{"tool_calls": SECRET}], "script_invalid"),
        ([{"tool_calls": [{"arguments": {}}]}], "script_invalid"),
        ([{"tool_calls": [{"name": "stop", "arguments": [1]}]}], "script_invalid"),
        ([{"text": "a", "cost_cents": "many"}], "script_invalid"),
        ({"responses": [], "subtasks": {"g": [SECRET]}}, "script_invalid"),
    ],
)
def test_a_bad_script_is_refused_before_a_run_exists(cli, state, tmp_path, content, code):
    _refused(_start(cli, state, _write(tmp_path / "bad.json", content)), code)
    assert cli("list", "--state-dir", state)[1][0]["runs"] == []


@pytest.mark.parametrize(
    "content",
    [
        [{"text": "Done.", "cost_cents": 1.0}],
        [{"text": "Done.", "worst_case_cents": 2.5}],
        {"responses": [{"text": "Done."}], "subtasks": {"child goal": {"subtasks": {}}}},
    ],
)
def test_a_script_the_fake_provider_accepts_is_not_refused(cli, state, tmp_path, content):
    code, _, err = _start(cli, state, _write(tmp_path / "ok.json", content))
    assert (code, err) == (0, "")


def test_a_script_that_is_not_text(cli, state, tmp_path):
    path = tmp_path / "bad.json"
    path.write_bytes(b"\xff\xfe\x00")
    _refused(_start(cli, state, path), "script_not_json")


@pytest.mark.parametrize(
    "extra,run_id,code",
    [
        ([], "bad id!", "invalid_run_id"),
        (["--tool", "no_such_tool"], "run-1", "unknown_tool"),
        (["--max-steps", "0"], "run-1", "invalid_run_limits"),
        (["--budget-cents", "-1"], "run-1", "invalid_run_limits"),
    ],
)
def test_bad_start_arguments(cli, state, script, extra, run_id, code):
    found = _refused(_start(cli, state, script, run_id, *extra), code)
    if code == "unknown_tool":
        assert "no_such_tool" in found["error"] and "--manifest" in found["hint"]
    if "--max-steps" in extra:
        assert "--max-steps must be 1 or more" in found["hint"]


def test_an_empty_goal(cli, state, script):
    _refused(_start(cli, state, script, goal=""), "invalid_goal")


@pytest.mark.parametrize(
    "content,code",
    [
        (None, "manifest_unreadable"),
        (SECRET, "manifest_not_json"),
        ([1], "manifest_invalid"),
        ({"tools": [{"name": SECRET}]}, "manifest_invalid"),
        ({**MANIFEST, "tools": [{**MANIFEST["tools"][0], "permission": SECRET}]},
         "manifest_invalid"),
    ],
)  # fmt: skip
def test_a_bad_manifest(cli, state, script, tmp_path, content, code):
    path = tmp_path / "manifest.json"
    if content is not None:
        _write(path, content)
    _refused(_start(cli, state, script, "run-1", "--manifest", path), code)


def test_a_reused_run_id_with_a_different_goal(cli, state, script):
    assert _start(cli, state, script)[0] == 0
    _refused(_start(cli, state, script, goal="Another."), "agent_run_exists")


@pytest.mark.parametrize("action", ["start", "list"])
def test_a_state_dir_that_is_not_private(cli, state, script, action):
    state.chmod(0o755)
    result = _start(cli, state, script) if action == "start" else cli("list", "--state-dir", state)
    assert "chmod 700" in _refused(result, "state_dir_not_private")["hint"]


def test_a_state_dir_that_is_a_file(cli, script):
    _refused(cli("list", "--state-dir", script), "state_dir_unusable")


def test_a_store_that_is_not_a_database(cli, state):
    _write(state / "reasoning.sqlite3", "not a database " * 100).chmod(0o600)
    _refused(cli("list", "--state-dir", state), "state_store_unavailable")


def test_a_kill_marker_that_cannot_be_created(cli, state, tmp_path):
    marker = tmp_path / "absent" / "kill"
    _refused(cli("kill", "--state-dir", state, "--kill-marker", marker), "kill_marker_unusable")


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["show", "run-1"],
        ["log", "run-1"],
        ["proposals"],
        ["replay", "run-1"],
        ["stop", "run-1"],
        ["answer", "run-1", "q", "yes"],
    ],
)
def test_a_missing_state_dir_is_refused_and_not_created(cli, tmp_path, argv):
    missing = tmp_path / "typo"
    _refused(cli(argv[0], "--state-dir", missing, *argv[1:]), "state_dir_missing")
    assert not missing.exists()


def test_unknown_run_and_proposal(cli, state):
    assert "list" in _refused(cli("show", "--state-dir", state, "nope"), "unknown_run")["hint"]
    _refused(cli("proposals", "--state-dir", state, "--show", "nope"), "unknown_proposal")


def _with_manifest(cli, state, script, tmp_path):
    manifest = _write(tmp_path / "manifest.json", MANIFEST)
    extra = ["--tool", "example_read", "--manifest", manifest]
    code, (out,), _ = _start(cli, state, script, "run-1", *extra)
    assert code == 0
    return manifest, out["question"]["question_id"]


def test_replay_and_answer_need_the_runs_manifest(cli, state, script, tmp_path):
    manifest, question = _with_manifest(cli, state, script, tmp_path)
    s = ["--state-dir", state, "run-1"]
    result = cli("replay", *s)
    assert "example_read" in _refused(result, "manifest_missing")["error"]
    assert result[1][0]["replayed"] is False
    resume = [*s, question, "yes", "--fake-script", script]
    _refused(cli("answer", *resume), "manifest_missing")
    changed = {**MANIFEST["tools"][0], "input_schema": {"type": "object", "properties": {}}}
    other = _write(tmp_path / "other.json", {**MANIFEST, "tools": [changed]})
    _refused(cli("answer", *resume, "--manifest", other), "catalog_digest_mismatch")
    # Neither refusal ended the run or used up the answer.
    code, (done,), _ = cli("answer", *resume, "--manifest", manifest)
    assert code == 0 and done["state"] == "completed"
    assert cli("replay", *s, "--manifest", manifest)[0] == 0


def test_a_corrupt_log(cli, tmp_path):
    h = Harness(tmp_path)
    h.loop([{"text": "ok"}]).start("run-1", "g", allowlist=["stop"], limits=limits())
    h.store.db.execute("DROP TRIGGER IF EXISTS agent_run_bodies_no_delete")
    for (name,) in h.store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='agent_run_bodies'"
    ).fetchall():
        h.store.db.execute(f"DROP TRIGGER {name}")
    h.store.db.execute("DELETE FROM agent_run_bodies")
    h.store.db.commit()
    s = ["--state-dir", tmp_path / "state"]
    for argv in (
        ["list", *s],
        ["show", *s, "run-1"],
        ["log", *s, "run-1"],
        ["replay", *s, "run-1"],
    ):
        assert "body_digest" in _refused(cli(*argv), "run_log_corrupt")["error"]
    assert cli("log", *s, "run-1")[1][0]["verified"] is False
    assert cli("stop", *s, "run-1")[0] == 0  # a stop never depends on the log's bodies


@pytest.mark.parametrize("defect", [RuntimeError, AttributeError, ValueError, KeyError])
def test_a_defect_still_propagates(cli, state, script, monkeypatch, defect):
    def broken(*a, **kw):
        raise defect("a bug")

    monkeypatch.setattr(AgentLoop, "start", broken)
    if defect is ValueError:
        # The command-line guard shortens an unhandled ValueError like any invalid value
        # (docs/cli-reference.md, "Full tracebacks"); TESSERA_DEBUG=1 lets it propagate.
        code, out, err = _start(cli, state, script)
        assert code == 1 and out == []
        assert err.startswith("tessera agent-run failed: a bug\n")
        assert "TESSERA_DEBUG=1" in err
        monkeypatch.setenv("TESSERA_DEBUG", "1")
    with pytest.raises(defect):
        _start(cli, state, script)


def test_a_wrong_sql_statement_still_propagates(cli, state, monkeypatch):
    import sqlite3

    monkeypatch.setattr(
        agent_run_cli.RunLog, "runs", lambda self, **kw: self.db.execute("SELECT nope FROM nope")
    )
    # A wrong statement is a defect that agent-run itself lets through, but the command-line
    # guard shortens every unhandled database error (docs/cli-reference.md, "Full tracebacks").
    code, out, err = cli("list", "--state-dir", state)
    assert code == 1 and out == []
    assert err.startswith("tessera agent-run failed: no such table: nope\n")
    assert "TESSERA_DEBUG=1" in err
    monkeypatch.setenv("TESSERA_DEBUG", "1")
    with pytest.raises(sqlite3.OperationalError):
        cli("list", "--state-dir", state)


# -- what state a run is in, and what to do next ----------------------------------------------


def test_stop_on_a_finished_run_says_so_and_records_nothing(cli, state, tmp_path):
    done = _write(tmp_path / "done.json", [{"text": "Done."}])
    _start(cli, state, done)
    code, (out,), _ = cli("stop", "--state-dir", state, "run-1")
    assert code == 0 and out["already_ended"] is True and out["state"] == "completed"
    assert "already ended" in out["message"]
    assert out["stop_requested"] is None and out["observed"] is None
    _, (shown,), _ = cli("show", "--state-dir", state, "run-1")
    assert shown["stop_requests"] == []
    assert "finished (completed)" in shown["next_steps"][0]


def test_kill_engaged_in_list_and_show(cli, state, script):
    s = ["--state-dir", state]
    _start(cli, state, script)
    for argv in (["list", *s], ["show", *s, "run-1"]):
        _, (out,), _ = cli(*argv)
        assert out["kill_engaged"] is False and "kill_marker" not in out
    cli("kill", *s)
    for argv in (["list", *s], ["show", *s, "run-1"]):
        _, (out,), _ = cli(*argv)
        assert out["kill_engaged"] is True
        assert out["kill_marker"] == str(state / "agent-loop.kill") and out["kill_hint"]
    assert "kill marker" in out["next_steps"][0]


def _command_in(step):
    return shlex.split(step[step.index("tessera agent-run ") :])[2:]


def test_answer_then_resume_by_following_next_steps(cli, state, script):
    s = ["--state-dir", state]
    goal = "Look at 'it'; -- then $stop"
    _, (out,), _ = _start(
        cli, state, script, "run-1", "--max-steps", "5", "--project-id", "p9", goal=goal
    )
    question = out["question"]["question_id"]
    _, (shown,), _ = cli("show", *s, "run-1")
    (step,) = shown["next_steps"]
    assert question in step and "--fake-script" in step

    code, (out,), _ = cli("answer", *s, "run-1", question, "yes")
    assert code == 0 and out["answer_recorded"] is True and out["answered"] == question
    resume = out["next_steps"][-1]
    assert "Resume" in resume

    again = _refused(cli("answer", *s, "run-1", question, "no"), "question_already_answered")
    assert again["hint"] == resume
    # The printed command, with the script filled in, really does resume the run.
    argv = [str(script) if word == "SCRIPT.json" else word for word in _command_in(resume)]
    code, (done,), _ = cli(*argv)
    assert code == 0 and done["state"] == "completed" and done["final_text"] == "Done."
    again = _refused(cli("answer", *s, "run-1", question, "no"), "question_already_answered")
    assert "log" in again["hint"]


def test_answer_with_a_script_resumes_and_reports_both(cli, state, script):
    _, (out,), _ = _start(cli, state, script)
    question = out["question"]["question_id"]
    s = ["--state-dir", state, "run-1"]
    wrong = _refused(cli("answer", *s, "q-wrong", "yes"), "no_open_question")
    assert question in wrong["hint"]
    _refused(cli("answer", *s, question, ""), "invalid_answer")
    _, (done,), _ = cli("answer", *s, question, "yes", "--fake-script", script)
    assert done["answer_recorded"] is True and done["state"] == "completed"
    assert "finished" in done["next_steps"][0]


def test_answering_a_stopped_run_is_refused(cli, state, script):
    _, (out,), _ = _start(cli, state, script)
    s = ["--state-dir", state]
    cli("stop", *s, "run-1")
    _, (shown,), _ = cli("show", *s, "run-1")
    assert "stop is recorded" in shown["next_steps"][0]
    assert _start(cli, state, script)[1][0]["state"] == "stopped"
    question = out["question"]["question_id"]
    _refused(cli("answer", *s, "run-1", question, "yes"), "run_already_ended")


def test_show_lists_unresolved_commits_with_their_idempotency_key(cli, tmp_path, monkeypatch):
    h = Harness(tmp_path)

    def crash(*a, **kw):
        raise SystemExit("before the commit result")

    monkeypatch.setattr("tessera_agent.agent_loop.ControlToolExecutor.commit", crash)
    with pytest.raises(SystemExit):
        h.loop([{"tool_calls": [submit()]}, {"text": "never"}]).start(
            "run-1", "Plan.", allowlist=ALL_TOOLS, limits=limits()
        )
    intent = next(e for e in h.events("run-1") if e["phase"] == "commit_intent")
    _, (shown,), _ = cli("show", "--state-dir", tmp_path / "state", "run-1")
    (commit,) = shown["unresolved_commits"]
    assert commit["idempotency_key"] == intent["idempotency_key"]
    assert intent["idempotency_key"] in shown["next_steps"][0]
    assert "--manifest" in shown["next_steps"][-1]


# -- check ------------------------------------------------------------------------------------


def test_check_exit_codes_formats_and_scope(tmp_path, capsys):
    import os

    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    argv = ["agent-run", "check", "--agents-dir", str(agents), "--trusted-uid", str(os.getuid())]
    base = {"version": 1, "agent": "chem", "project_id": "p1"}
    _write(agents / "chem.json", {**base, "goal": "g", "tools": ["stop"]}).chmod(0o600)
    assert main(argv) == 1
    assert "orphan_profile" in capsys.readouterr().out
    _write(agents / "chem.policy.json", base).chmod(0o600)
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert "all checks passed" in text and "does NOT verify credentials" in text
    assert main([*argv, "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and "control plane" in report["scope_note"]
