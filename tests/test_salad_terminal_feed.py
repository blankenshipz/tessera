"""ADR 0263: the executor's terminal-attempt feed. One closed, owner-only JSON line per attempt
end, never duplicated by a replay or restart. Isolated fakes only: no live Salad, no network,
no database."""

import json
import os
import stat
from datetime import UTC, datetime

import pytest
from test_campaign_salad_executor import FINAL, PROFILE, RECEIPT, WORKER, Harness, item

from tessera_control.campaign_salad_executor import (
    RouteExitedWithoutReceipt,
    SaladCampaignExecutor,
)
from tessera_control.salad_no_manifest import NO_MANIFEST_REASONS, outcome_reason
from tessera_control.salad_terminal_feed import FEED_SCHEMA, TerminalFeed, feed_entry

# A fake Salad early exit: the container exited 1 about 160 s in, the guardian reconciled the
# route, and the live check's receipt is a failure with no manifest.
EARLY_EXIT_RECEIPT = dict(RECEIPT, status="failed", reason="workload_exited", stop_confirmed=False)
EXIT_EVENTS = {
    "outcome": "read",
    "events": ["instance_exited"],
    "exit_codes": [1],
}


def feed_lines(tmp_path):
    path = tmp_path / "work" / "terminal-attempts.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def routed(phase="route_started", **over):
    return item(phase, campaign_id="camp_1", stage_key="train-seg1", **over)


def test_a_normal_completion_writes_one_manifest_line_and_journals_only_outcome_recorded(
    tmp_path,
):
    h = Harness(tmp_path)
    h.control.final = dict(FINAL)
    h.control.items = [routed()]
    actions = h.executor.run_once()
    assert [(a["action"], a["detail"]) for a in actions] == [("outcome_recorded", "manifest")]
    [line] = feed_lines(tmp_path)
    assert line == {
        "schema": FEED_SCHEMA,
        "at": line["at"],
        "campaign_id": "camp_1",
        "attempt_id": "att_1",
        "stage_key": "train-seg1",
        "outcome": "manifest",
        "manifest": True,
        "partial": False,
        "reason": None,
        "via": "finish",
    }
    assert datetime.strptime(line["at"], "%Y-%m-%dT%H:%M:%SZ")
    path = tmp_path / "work" / "terminal-attempts.jsonl"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_an_early_exit_with_no_manifest_writes_one_closed_line(tmp_path, monkeypatch):
    import tessera_control.salad_no_manifest as module

    monkeypatch.setattr(module, "nonzero_exit_codes", lambda events: [1] if events else [])
    h = Harness(tmp_path, receipt=EARLY_EXIT_RECEIPT)
    h.control.final = dict(FINAL, status="stopped", start_events=EXIT_EVENTS, container_log={})
    h.control.items = [routed()]
    actions = h.executor.run_once()
    outcomes = [a for a in actions if a["action"] == "outcome_recorded"]
    assert [(a["attempt_id"], a["detail"]) for a in outcomes] == [("att_1", "no_manifest")]
    [line] = feed_lines(tmp_path)
    assert line["outcome"] == "no_manifest:container_exited_nonzero"
    assert line["manifest"] is False and line["reason"] == "container_exited_nonzero"
    assert line["via"] == "finish" and line["campaign_id"] == "camp_1"
    # Closed fields only: no receipt text, stderr, provider status or path.
    assert set(line) == {
        "schema",
        "at",
        "campaign_id",
        "attempt_id",
        "stage_key",
        "outcome",
        "manifest",
        "partial",
        "reason",
        "via",
    }
    assert "workload_exited" not in json.dumps(line)


def test_a_live_check_exit_without_receipt_writes_one_line_and_replay_adds_none(tmp_path):
    def runner(config_path, receipt_dir, timeout):
        raise RouteExitedWithoutReceipt("exited:1")

    h = Harness(tmp_path, runner=runner)
    h.control.record_no_receipt = lambda attempt, route: h.control._c("no_receipt", attempt)
    h.control.items = [routed()]
    actions = h.executor.run_once()
    assert ("no_receipt_reported", "att_1") in [(a["action"], a["attempt_id"]) for a in actions]
    assert [line["outcome"] for line in feed_lines(tmp_path)] == [
        "no_manifest:live_check_no_receipt"
    ]
    # The same report replayed in this process (a resumed attempt): no second line.
    h.executor._report_no_receipt(routed(phase="executing"))
    assert len(feed_lines(tmp_path)) == 1


def test_a_restarted_executor_never_writes_a_second_line_for_the_same_attempt(tmp_path):
    first = Harness(tmp_path, receipt=EARLY_EXIT_RECEIPT)
    first.executor._signal_terminal(routed(), "guardian_reconciled", "finish")
    assert len(feed_lines(tmp_path)) == 1
    # A new process (same configuration and work directory) replays the same attempt's end.
    second = SaladCampaignExecutor(
        first.config,
        PROFILE,
        first.control,
        worker_principal_id=WORKER,
        route_runner=lambda *args: None,
        importer=lambda *args, **kwargs: [],
    )
    second._signal_terminal(routed(), "live_check_no_receipt", "no_receipt")
    second._signal_terminal(routed(), None, "finish")
    lines = feed_lines(tmp_path)
    assert [line["outcome"] for line in lines] == ["no_manifest:guardian_reconciled"]
    # Another attempt still gets its own line.
    second._signal_terminal(routed(attempt_id="att_2"), None, "finish")
    assert [line["attempt_id"] for line in feed_lines(tmp_path)] == ["att_1", "att_2"]


def test_a_failed_feed_write_is_noted_retried_and_never_blocks_the_outcome(tmp_path):
    h = Harness(tmp_path)
    h.control.final = dict(FINAL)
    path = tmp_path / "work" / "terminal-attempts.jsonl"
    path.write_text("")
    path.chmod(0o644)  # not private: refused
    h.control.items = [routed()]
    actions = h.executor.run_once()
    names = [a["action"] for a in actions]
    assert "outcome_recorded" in names and "terminal_feed_failed" in names
    assert "record_outcome" in h.names()
    path.chmod(0o600)
    h.control.items = []
    h.executor.run_once()
    assert [line["outcome"] for line in feed_lines(tmp_path)] == ["manifest"]


def test_the_feed_rotates_once_and_still_remembers_rotated_attempts(tmp_path):
    feed = TerminalFeed(tmp_path / "feed.jsonl", max_bytes=600)
    at = datetime(2026, 12, 5, 3, 42, 26, tzinfo=UTC)
    for index in range(6):
        feed.signal(feed_entry({"attempt_id": f"att_{index}"}, reason=None, via="finish", at=at))
    assert (tmp_path / "feed.jsonl.1").exists()
    assert (tmp_path / "feed.jsonl").stat().st_size <= 600
    again = TerminalFeed(tmp_path / "feed.jsonl", max_bytes=600)
    replay = feed_entry({"attempt_id": "att_5"}, reason=None, via="finish", at=at)
    assert again.signal(replay) is False


def test_reasons_and_paths_are_closed():
    at = datetime(2026, 12, 5, tzinfo=UTC)
    with pytest.raises(ValueError):
        feed_entry({"attempt_id": "att_1"}, reason="stderr: boom", via="finish", at=at)
    with pytest.raises(ValueError):
        feed_entry({"attempt_id": "att_1"}, reason=None, via="elsewhere", at=at)
    entry = feed_entry(
        {"attempt_id": "att_1", "campaign_id": "bad id\nx", "stage_key": "s" * 500},
        reason="route_lost_stopped",
        via="route_lost",
        at=at,
    )
    assert entry["campaign_id"] is None and entry["stage_key"] is None
    assert entry["at"] == "2026-12-05T00:00:00Z"


def _attempt_reasons(tmp_path, receipt, final, *, lease=True, importer=None):
    """Run one finish; return (journal reason, feed reason) for the attempt."""
    h = Harness(tmp_path, receipt=receipt)
    h.control.final = final
    if not lease:
        h.executor._lease_for = lambda item: None
    h.control.items = [routed()]
    actions = h.executor.run_once()
    journal = [a["detail"] for a in actions if a["action"] == "attempt_ended_without_manifest"]
    [line] = feed_lines(tmp_path)
    return journal, line["reason"]


@pytest.mark.parametrize(
    ("receipt", "final", "reason", "lease"),
    [
        pytest.param(
            dict(RECEIPT, status="failed", stop_confirmed=False),
            dict(FINAL, status="reconciled"),
            "guardian_reconciled",
            True,
            id="reconciled-crash-no-exit-code",
        ),
        pytest.param(
            dict(RECEIPT, status="failed", stop_confirmed=False),
            dict(FINAL, status="stopped"),
            "receipt_other",
            False,
            id="lost-lease",
        ),
        pytest.param(
            dict(RECEIPT, status="passed"),
            dict(FINAL),
            "receipt_passed",
            False,
            id="passed-no-lease",
        ),
        pytest.param(
            dict(
                RECEIPT,
                status="inconclusive",
                guardian_stop_cause="allocation_changed",
                custody_work_begun=True,
                stop_confirmed=False,
            ),
            dict(FINAL, status="stopped"),
            "interrupted_after_custody",
            True,
            id="provider-move",
        ),
    ],
)
def test_one_attempt_has_one_reason_in_the_journal_the_feed_and_the_function(
    tmp_path, receipt, final, reason, lease
):
    journal, feed = _attempt_reasons(tmp_path, receipt, final, lease=lease)
    assert journal == [reason] and feed == reason
    assert outcome_reason(receipt, final) == reason
    assert reason in NO_MANIFEST_REASONS


def test_a_group_stop_report_alone_writes_no_feed_line_and_the_outcome_writes_it(tmp_path):
    h = Harness(tmp_path)
    h.control.final = dict(FINAL, status="stopped")
    calls = []
    real = h.executor._signal_terminal
    h.executor._signal_terminal = lambda *a, **k: (calls.append((a, k)), real(*a, **k))[1]
    h.executor._report_group_stop(routed())
    assert calls == [] and feed_lines(tmp_path) == []
    h.executor._signal_terminal = real
    h.control.items = [routed()]
    h.executor.run_once()
    [line] = feed_lines(tmp_path)
    assert line["via"] == "finish" and line["outcome"] != "no_manifest:group_stopped"


def test_an_unreadable_feed_leaves_the_entry_pending_and_it_is_written_later(tmp_path, monkeypatch):
    feed = TerminalFeed(tmp_path / "feed.jsonl")
    at = datetime(2026, 12, 5, tzinfo=UTC)
    entry = feed_entry({"attempt_id": "att_1"}, reason=None, via="finish", at=at)
    import tessera_control.salad_terminal_feed as module

    real = module._read_lines

    def broken(path, cap):
        raise OSError("read failed")

    monkeypatch.setattr(module, "_read_lines", broken)
    with pytest.raises(OSError):
        feed.signal(entry)
    assert feed.pending == 1
    monkeypatch.setattr(module, "_read_lines", real)
    feed.flush()
    assert feed.pending == 0
    assert [json.loads(x)["attempt_id"] for x in (tmp_path / "feed.jsonl").read_text().split()] == [
        "att_1"
    ]


def test_a_rotated_in_file_that_is_not_private_is_refused(tmp_path, monkeypatch):
    feed = TerminalFeed(tmp_path / "feed.jsonl", max_bytes=300)
    at = datetime(2026, 12, 5, tzinfo=UTC)
    feed.signal(feed_entry({"attempt_id": "att_0"}, reason=None, via="finish", at=at))
    real_open = os.open

    def loose(path, flags, mode=0o777, **kw):
        fd = real_open(path, flags, mode, **kw)
        if (
            str(path) == str(tmp_path / "feed.jsonl")
            and flags & os.O_CREAT
            and (tmp_path / "feed.jsonl.1").exists()
        ):
            os.fchmod(fd, 0o644)
        return fd

    monkeypatch.setattr(os, "open", loose)
    with pytest.raises(ValueError):
        feed.signal(feed_entry({"attempt_id": "att_1"}, reason=None, via="finish", at=at))
