"""The idle-slot sweep keeps its writer-lock time short (parity with the old correlated query).

The old query probed ``events`` once per reserved attempt of every idle campaign. The sweep now
selects candidate attempts from the campaign tables first and reads ``events`` once per
candidate campaign, bounded by the campaign's current-spell cursor range."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tessera_control import campaign_slot_reclaim as reclaim
from tessera_control.campaign_slot_reclaim import (
    FREED_SQL,
    SLOT_FREED_EVENT,
    UNRECORDED_SQL,
    idle_slot_holders,
    record_freed_slots,
)

SCHEMA = """
CREATE TABLE campaigns (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE campaign_stage_attempts (id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL,
    stage_key TEXT NOT NULL, attempt INTEGER NOT NULL, status TEXT NOT NULL, grant_id TEXT,
    provider_id TEXT, UNIQUE(campaign_id, stage_key, attempt));
CREATE TABLE campaign_step_intents (id INTEGER PRIMARY KEY, campaign_id TEXT, stage_key TEXT,
    attempt INTEGER, step TEXT);
CREATE TABLE events (cursor INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
    event_type TEXT NOT NULL, payload_json TEXT NOT NULL);
CREATE INDEX events_by_project ON events(project_id, cursor);
CREATE INDEX events_by_type ON events(event_type, cursor);
"""


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def _event(connection, project, event_type, **payload) -> None:
    connection.execute(
        "INSERT INTO events (project_id, event_type, payload_json) VALUES (?,?,?)",
        (project, event_type, json.dumps(payload)),
    )


def _fixture() -> sqlite3.Connection:
    """Idle campaigns c01..c08 over two projects, each with two attempts; mixed history."""
    db = _connect()
    for n in range(1, 9):
        cid = f"c{n:02d}"
        project = "p1" if n % 2 else "p2"
        status = "blocked" if n != 7 else "running"
        db.execute("INSERT INTO campaigns VALUES (?,?,?)", (cid, project, status))
        for attempt in (1, 2):
            db.execute(
                "INSERT INTO campaign_stage_attempts VALUES (?,?,?,?,'reserved',NULL,'prov')",
                (f"{cid}-a{attempt}", cid, "s1", attempt),
            )
    db.execute("UPDATE campaign_stage_attempts SET grant_id='g' WHERE id='c02-a1'")
    db.execute("UPDATE campaign_stage_attempts SET provider_id=NULL WHERE id='c03-a2'")
    db.execute("INSERT INTO campaign_step_intents VALUES (1,'c04','s1',2,'issue_grant')")
    # c01: both recorded; c02: a2 recorded; c05: a1 recorded before an unblock (stale);
    # c06: recorded after a resume to a non-idle status; c08: a1 recorded, other project noise.
    _event(db, "p1", SLOT_FREED_EVENT, attempt_id="c01-a1")
    _event(db, "p1", SLOT_FREED_EVENT, attempt_id="c01-a2")
    _event(db, "p2", SLOT_FREED_EVENT, attempt_id="c02-a2")
    _event(db, "p1", SLOT_FREED_EVENT, attempt_id="c05-a1")
    _event(db, "p1", SLOT_FREED_EVENT, attempt_id="c05-a2")
    _event(db, "p1", "campaign.unblocked", campaign_id="c05", resulting_status="running")
    _event(db, "p2", SLOT_FREED_EVENT, attempt_id="c06-a1")
    _event(db, "p2", "campaign.approved", campaign_id="c06", resulting_status="running")
    _event(db, "p2", SLOT_FREED_EVENT, attempt_id="c06-a2")
    _event(db, "p2", "campaign.unblocked", campaign_id="c06", resulting_status="blocked")
    _event(db, "p2", SLOT_FREED_EVENT, attempt_id="c08-a1")
    _event(db, "p1", SLOT_FREED_EVENT, attempt_id="c08-a2")  # wrong project: does not count
    return db


def _old_holders(db, after=None, limit=1000) -> list[str]:
    return [
        r["id"]
        for r in db.execute(
            f"""SELECT DISTINCT c.id FROM campaign_stage_attempts a
            JOIN campaigns c ON c.id=a.campaign_id
            WHERE a.provider_id IS NOT NULL AND {FREED_SQL} AND {UNRECORDED_SQL}
            AND c.id > ? ORDER BY c.id LIMIT ?""",
            (after or "", limit),
        )
    ]


def _old_attempts(db, campaign_id) -> list[str]:
    return [
        r["id"]
        for r in db.execute(
            f"""SELECT a.* FROM campaign_stage_attempts a JOIN campaigns c ON c.id=a.campaign_id
            WHERE a.campaign_id=? AND a.provider_id IS NOT NULL AND {FREED_SQL}
            AND {UNRECORDED_SQL} ORDER BY a.stage_key, a.attempt""",
            (campaign_id,),
        )
    ]


def test_holders_match_the_old_query_for_every_window():
    db = _fixture()
    expected = _old_holders(db)
    assert expected, "fixture must have work"
    assert idle_slot_holders(db, limit=1000)[0] == expected
    for limit in (1, 2, 3, 100):
        for after in (None, "", "c01", "c03", "c05", "c08", "zzz"):
            ids, nxt = idle_slot_holders(db, after=after, limit=limit)
            assert ids == _old_holders(db, after, limit)
            assert nxt == (ids[-1] if ids and len(ids) >= limit else None)


def test_limit_pages_in_id_order_and_wraps_when_short():
    db = _fixture()
    everything = _old_holders(db)
    seen: list[str] = []
    after = None
    for _ in range(len(everything) + 2):
        ids, after = idle_slot_holders(db, after=after, limit=2)
        seen.extend(ids)
        if after is None:
            break
    assert seen == everything


def test_record_freed_slots_matches_old_attempts_and_order_and_is_idempotent():
    db = _fixture()
    written: list[tuple[str, str]] = []

    def writer(connection, campaign, event_type, payload):
        written.append((campaign["id"], payload["attempt_id"]))
        _event(
            connection,
            campaign["project_id"],
            event_type,
            attempt_id=payload["attempt_id"],
        )

    for cid in [r["id"] for r in db.execute("SELECT id FROM campaigns ORDER BY id")]:
        written.clear()
        want = _old_attempts(db, cid)
        got = record_freed_slots(db, cid, trigger="t", record_event=writer)
        assert [item["attempt_id"] for item in got] == want
        assert [attempt for _, attempt in written] == want
        assert record_freed_slots(db, cid, trigger="t", record_event=writer) == []
        assert _old_attempts(db, cid) == []


def test_non_idle_or_unknown_campaign_records_nothing():
    db = _fixture()
    assert record_freed_slots(db, "c07", trigger="t", record_event=lambda *a: None) == []
    assert record_freed_slots(db, "nope", trigger="t", record_event=lambda *a: None) == []


def _plan(db, sql, params=()) -> str:
    return "\n".join(r["detail"] for r in db.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_candidate_selection_never_touches_events():
    db = _fixture()
    plan = _plan(db, f"SELECT DISTINCT c.id, c.project_id {reclaim._CANDIDATE_FROM} ORDER BY c.id")
    assert "events" not in plan
    old = _plan(
        db,
        f"""SELECT DISTINCT c.id FROM campaign_stage_attempts a
        JOIN campaigns c ON c.id=a.campaign_id
        WHERE a.provider_id IS NOT NULL AND {FREED_SQL} AND {UNRECORDED_SQL}""",
    )
    assert "CORRELATED" in old and "events" in old  # the shape this change removed


def test_events_reads_are_per_campaign_and_cursor_bounded_not_per_attempt():
    db = _fixture()
    # Add many reserved attempts to one campaign: events reads must not grow with them.
    for n in range(3, 40):
        db.execute(
            "INSERT INTO campaign_stage_attempts VALUES (?,?,?,?,'reserved',NULL,'prov')",
            (f"c01-b{n}", "c01", f"s{n}", 1),
        )
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    idle_slot_holders(db, limit=1000)
    db.set_trace_callback(None)
    event_reads = [s for s in statements if "FROM events" in s]
    campaigns = len(_old_holders(db)) + 3  # campaigns scanned never exceed the idle ones
    assert 0 < len(event_reads) <= 2 * 8
    assert len(event_reads) <= 2 * campaigns + 8
    # The slot-freed probe is bounded by the spell cursor.
    probes = [s for s in statements if "e.event_type" in s]
    assert probes and all("e.cursor >" in s for s in probes)


def test_events_probe_uses_an_index_with_cursor_range():
    db = _fixture()
    plan = _plan(
        db,
        """SELECT json_extract(e.payload_json, '$.attempt_id') FROM events e
        WHERE e.event_type=? AND e.cursor > ? AND e.project_id=?""",
        (SLOT_FREED_EVENT, 0, "p1"),
    )
    assert "SEARCH" in plan and "cursor>" in plan
    assert "SCAN" not in plan


@pytest.mark.parametrize("limit", [1, 2])
def test_stops_scanning_once_the_limit_is_met(limit):
    db = _fixture()
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    ids, _ = idle_slot_holders(db, limit=limit)
    db.set_trace_callback(None)
    assert len(ids) == limit
    full: list[str] = []
    db.set_trace_callback(full.append)
    idle_slot_holders(db, limit=1000)
    db.set_trace_callback(None)
    assert len([s for s in statements if "FROM events" in s]) < len(
        [s for s in full if "FROM events" in s]
    )
