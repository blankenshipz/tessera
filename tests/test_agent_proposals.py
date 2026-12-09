"""The agent proposal log: append-only states, plain-text export, no database needed to read."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tessera_agent.agent_proposals import ProposalLog, describe_request, export
from tessera_agent.remote_reasoning_store import ReasoningStore

REQUEST = {
    "spec": {
        "version": 2,
        "name": "Does a larger basis set lower the error on the validation split?",
        "budget_cap_cents": 80,
        "stages": [
            {"key": "train", "max_duration_seconds": 3600, "inputs": [{"snapshot_id": "snap_1"}]},
            {"key": "eval", "max_duration_seconds": 1800},
        ],
    }
}


@pytest.fixture
def log(tmp_path):
    return ProposalLog(ReasoningStore(tmp_path / "state"))


def test_describe_request_reads_plain_fields():
    found = describe_request(REQUEST)
    assert found["hypothesis"].startswith("Does a larger basis set")
    assert found["tests"] == ["train", "eval"]
    assert found["est_cost_cents"] == 80
    assert found["est_gpu_hours"] == 1.5
    assert found["data_scopes"] == ["snap_1"]
    assert describe_request({"spec": {"name": "x"}})["est_cost_cents"] is None


def test_states_append_and_latest_wins(log):
    first = log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
        now=100.0, request=REQUEST, preview_digest="d" * 64,
    )  # fmt: skip
    pid = first["proposal_id"]
    assert first["state"] == "proposed" and first["est_cost_cents"] == 80
    # The same state again is a no-op (a re-preview of the same request).
    again = log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
        now=101.0, request=REQUEST,
    )  # fmt: skip
    assert again["proposal_id"] == pid and len(again["history"]) == 1
    log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="submitted",
        now=102.0, pid=pid, campaign_id="campaign_1",
    )  # fmt: skip
    shown = log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="approved", now=103.0, pid=pid
    )
    assert shown["state"] == "approved"
    assert shown["campaign_id"] == "campaign_1"
    assert shown["submitted_at"] == 102.0
    assert [h["state"] for h in shown["history"]] == ["proposed", "submitted", "approved"]
    assert log.by_campaign("campaign_1")["proposal_id"] == pid
    with pytest.raises(ValueError, match="cannot move"):
        log.record(
            agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
            now=104.0, pid=pid,
        )  # fmt: skip
    with pytest.raises(ValueError, match="another agent"):
        log.record(
            agent="other-agent", project_id="p1", run_id="r1", state="running", now=105.0, pid=pid
        )


def test_rows_are_append_only(log):
    log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
        now=100.0, request=REQUEST,
    )  # fmt: skip
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        log.db.execute("UPDATE agent_proposals SET state='finished'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        log.db.execute("DELETE FROM agent_proposals")


def test_export_markdown_and_jsonl(log):
    shown = log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
        now=1_764_800_000.0, request=REQUEST,
    )  # fmt: skip
    log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="refused",
        now=1_764_800_001.0, pid=shown["proposal_id"], code="agent_cap_concurrency",
    )  # fmt: skip
    md = export(log.list(agent="chem-researcher"), "md")
    assert md.startswith("# Agent proposals\n")
    line = md.splitlines()[2]
    assert "chem-researcher | refused" in line
    assert '"Does a larger basis set' in line and "est 80c" in line
    assert "code agent_cap_concurrency" in line
    rows = [json.loads(x) for x in export(log.list(), "jsonl").splitlines()]
    assert rows[0]["state"] == "refused" and rows[0]["summary"] == line[2:]
    assert log.list(state="proposed") == []
    assert export([], "md").endswith("- (none)\n")
    with pytest.raises(ValueError):
        export([], "csv")


def test_cli_lists_shows_and_exports(tmp_path, capsys):
    from tessera_control.cli import main

    state = tmp_path / "state"
    log = ProposalLog(ReasoningStore(state))
    shown = log.record(
        agent="chem-researcher", project_id="p1", run_id="r1", state="proposed",
        now=1_764_800_000.0, request=REQUEST,
    )  # fmt: skip
    log.db.close()
    assert main(["agent-run", "proposals", "--state-dir", str(state), "--export", "md"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Agent proposals\n") and "chem-researcher | proposed" in out
    assert main(["agent-run", "proposals", "--state-dir", str(state), "--export", "jsonl"]) == 0
    row = json.loads(capsys.readouterr().out.splitlines()[0])
    assert row["proposal_id"] == shown["proposal_id"] and row["est_cost_cents"] == 80
    argv = ["agent-run", "proposals", "--state-dir", str(state), "--show", shown["proposal_id"]]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["history"][0]["state"] == "proposed"
    assert main([*argv[:-1], "prop_missing"]) == 1
    listed = ["agent-run", "proposals", "--state-dir", str(state), "--state", "submitted"]
    assert main(listed) == 0
    assert json.loads(capsys.readouterr().out) == {"proposals": []}
