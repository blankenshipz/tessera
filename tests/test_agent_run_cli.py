"""``tessera agent-run`` (fake provider only) and the MCP loop tools as views onto the agent
runs' switches (ADR 0203). No network and no model call."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tessera_control.cli import main
from tessera_mcp.client import ControlClient
from tessera_mcp.config import Config
from tessera_mcp.server import create_server


def _cli(capsys, *argv):
    code = main(["agent-run", *argv])
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    return code, [json.loads(line) for line in lines]


@pytest.fixture
def state(tmp_path):
    directory = tmp_path / "runs"
    directory.mkdir(mode=0o700)
    return directory


def _script(tmp_path, responses, name="script.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"responses": responses}))
    return path


ASK = {"name": "ask_owner", "arguments": {"question": "Proceed?"}}
NOTE = {"name": "write_note", "arguments": {"scope": "run", "text": "looked"}}
LOOP_TOOLS = ["--tool", "ask_owner", "--tool", "write_note", "--tool", "stop"]


def test_start_answer_show_log_list_and_replay(tmp_path, state, capsys):
    script = _script(tmp_path, [{"tool_calls": [NOTE]}, {"tool_calls": [ASK]}, {"text": "Done."}])
    s = ["--state-dir", str(state)]
    code, (out,) = _cli(
        capsys, "start", *s, "run-1", "--fake-script", str(script), "--goal", "Look.", *LOOP_TOOLS
    )
    assert code == 0 and out["state"] == "waiting_owner" and out["synthetic"] is True
    question = out["question"]["question_id"]
    code, (shown,) = _cli(capsys, "show", *s, "run-1")
    assert shown["question"]["question"] == "Proceed?"
    assert shown["provider"] == {"id": "fake", "model": "fake-scripted", "synthetic": True}
    code, (done,) = _cli(
        capsys, "answer", *s, "run-1", question, "yes", "--fake-script", str(script)
    )
    assert done["state"] == "completed" and done["final_text"] == "Done."
    code, events = _cli(capsys, "log", *s, "run-1")
    assert code == 0 and events[0]["seq"] == 1 and events[-1]["state"] == "completed"
    assert {"row_sha256", "prev_sha256", "output_sha256"} <= set(events[0])
    code, (listed,) = _cli(capsys, "list", *s)
    assert [r["run_id"] for r in listed["runs"]] == ["run-1"]
    code, (replayed,) = _cli(capsys, "replay", *s, "run-1")
    assert code == 0 and replayed["replayed"] is True


def test_non_loop_tools_are_refused_without_a_control_plane(tmp_path, state, capsys):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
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
        )
    )
    script = _script(
        tmp_path,
        [
            {"tool_calls": [{"name": "example_read", "arguments": {}}]},
            {"tool_calls": [{"name": "stop", "arguments": {"summary": "nothing to do"}}]},
        ],
    )
    code, (out,) = _cli(
        capsys,
        "start",
        "--state-dir",
        str(state),
        "run-2",
        "--fake-script",
        str(script),
        "--goal",
        "g",
        "--tool",
        "stop",
        "--tool",
        "example_read",
        "--manifest",
        str(manifest),
    )
    assert out["state"] == "completed" and out["final_text"] == "nothing to do"
    code, events = _cli(capsys, "log", "--state-dir", str(state), "run-2")
    refusal = next(e for e in events if e["kind"] == "refusal")
    assert (refusal["tool_name"], refusal["refusal_code"]) == ("example_read", "tool_unavailable")


def test_stop_and_kill_from_the_cli(tmp_path, state, capsys):
    s = ["--state-dir", str(state)]
    script = _script(tmp_path, [{"tool_calls": [ASK]}, {"text": "never"}])
    _cli(capsys, "start", *s, "run-3", "--fake-script", str(script), "--goal", "g", *LOOP_TOOLS)
    code, (stopped,) = _cli(capsys, "stop", *s, "run-3")
    assert stopped["stop_requested"] == 1
    code, (shown,) = _cli(capsys, "show", *s, "run-3")
    assert shown["state"] == "waiting_owner" and shown["stop_requests"] == [1]
    code, (killed,) = _cli(capsys, "kill", *s)
    assert killed == {
        "engaged": True,
        "already": False,
        "lift": "the operator removes the marker file",
    }
    assert (state / "agent-loop.kill").stat().st_mode & 0o777 == 0o600
    assert _cli(capsys, "kill", *s)[1][0]["already"] is True
    code, (started,) = _cli(
        capsys, "start", *s, "run-4", "--fake-script", str(script), "--goal", "g", *LOOP_TOOLS
    )
    assert started["state"] == "killed"


def _server(tmp_path, **flags):
    reference = tmp_path / "tok"
    reference.write_text("synthetic-token")
    reference.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"),
        httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    return create_server(client, **flags)


def _call(server, name, arguments=None):
    result = asyncio.run(server.call_tool(name, arguments or {}))
    return result[1] if isinstance(result, tuple) else result


def test_mcp_status_and_pause_are_views_onto_the_run_switches(tmp_path, state, capsys):
    s = ["--state-dir", str(state)]
    script = _script(tmp_path, [{"tool_calls": [NOTE]}, {"tool_calls": [NOTE]}, {"text": "x"}])
    marker = state / "agent-loop.kill"
    server = _server(tmp_path, agent_loop_marker=marker, agent_run_store=state)
    assert _call(server, "tessera_agent_loop_status")["agent_runs"] is None  # no log yet
    _cli(capsys, "start", *s, "run-5", "--fake-script", str(script), "--goal", "g", *LOOP_TOOLS)
    status = _call(server, "tessera_agent_loop_status")
    assert status["global_kill_engaged"] is False
    (run,) = status["agent_runs"]
    assert run["state"] == "completed" and run["stop_observed"] is None
    # The MCP pause engages the same marker: a run started now is killed and logs it.
    assert _call(server, "tessera_pause_agent_loop", {"reason": "hold"})["engaged"] is True
    _cli(capsys, "start", *s, "run-6", "--fake-script", str(script), "--goal", "g", *LOOP_TOOLS)
    status = _call(server, "tessera_agent_loop_status")
    killed = next(r for r in status["agent_runs"] if r["run_id"] == "run-6")
    assert killed["state"] == "killed" and killed["stop_observed"]["code"] == "killed"
    assert killed["stop_observed"]["ref"] == "marker"


def test_agent_run_store_requires_the_marker(tmp_path, state):
    with pytest.raises(ValueError):
        _server(tmp_path, agent_run_store=state)
