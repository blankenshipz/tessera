"""Worker enrollment expiry (ADR 0240): severities, the credential-health view, operator alerts
and the once-per-crossing audit event. Synthetic tokens only; a test asserts none is exposed."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tessera_control import worker_enrollment_health as weh
from tessera_control.api import create_app
from tessera_control.store import _connect, initialize_state
from tessera_control.workers import WorkerRegistryStore

NOW = datetime(2030, 1, 10, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
TOKEN = "worker_" + "q" * 48


def _z(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


# -- classify --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("issued_ago", "expires_in", "severity", "deadline"),
    [
        (DAY, 20 * HOUR, "ok", "not_after"),  # a renewed executor: expiry is always < 24 h
        (6 * DAY - HOUR, 20 * HOUR, "ok", "not_after"),  # cap 25 h away: outside the window
        (6 * DAY, 20 * HOUR, "warning", "not_after"),  # cap exactly 24 h away
        (6 * DAY + 18 * HOUR, 5 * HOUR, "critical", "not_after"),  # cap 6 h away
        (2 * DAY, 5 * HOUR, "critical", "expires_at"),  # renewals stopped
        (7 * DAY, HOUR, "expired", "not_after"),  # the seven-day bound passed
        (DAY, -HOUR, "expired", "expires_at"),  # not renewed in time
    ],
)
def test_classify(issued_ago, expires_in, severity, deadline):
    got = weh.classify(NOW - issued_ago, NOW + expires_in, NOW)
    assert got[0] == severity
    assert got[3] == deadline


def test_classify_unreadable_is_expired():
    assert weh.classify(None, NOW, NOW)[0] == "expired"
    assert weh.classify(NOW, None, NOW)[0] == "expired"


def test_expiry_at_the_cap_is_not_reported_as_renewal_overdue():
    # Renewal cannot pass the cap, so expiry == cap within 6 h is the cap (enroll), not overdue.
    issued = NOW - 7 * DAY + 3 * HOUR
    severity, reason, _, bound = weh.classify(issued, issued + 7 * DAY, NOW)
    assert (severity, bound) == ("critical", "not_after")
    assert "enroll a replacement" in reason


# -- the store-backed views ------------------------------------------------------------------


def _owner(state: Path) -> dict[str, str]:
    name, value = state.joinpath("owner.header").read_text().strip().split(": ", 1)
    return {name: value}


@pytest.fixture
def world(tmp_path: Path):
    state = tmp_path / "state"
    initialize_state(state)
    client = TestClient(create_app(state))
    owner = _owner(state)
    project = client.post(
        "/projects", headers=owner | {"Idempotency-Key": "p"}, json={"name": "Enrollments"}
    ).json()
    issued = client.post(
        "/credentials",
        headers=owner | {"Idempotency-Key": "w"},
        json={
            "token": TOKEN,
            "kind": "worker",
            "audience": "worker",
            "project_id": project["id"],
            "expires_at": (datetime.now(UTC) + HOUR).isoformat(),
        },
    )
    assert issued.status_code == 201
    worker = issued.json()
    actor = client.app.state.store.authenticate(owner["Authorization"].removeprefix("Bearer "))
    WorkerRegistryStore(state).register_worker(
        actor,
        str(project["id"]),
        "register",
        "register-digest",
        {
            "worker_principal_id": worker["principal_id"],
            "approved_build_identifier": "test-executor",
            "approved_build_digest": "b" * 64,
            "trust_class": "test",
            "region": "local",
        },
    )
    return state, client, owner, worker


def _set(state: Path, credential_id: str, issued: datetime, expires: datetime) -> None:
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute(
            "UPDATE credentials SET created_at=?, expires_at=? WHERE id=?",
            (_z(issued), _z(expires), credential_id),
        )


def _items(state: Path, org_id: str = "org_local", now: datetime = NOW):
    connection = _connect(state / "tessera.sqlite3")
    try:
        return weh.enrollments(connection, org_id, now)
    finally:
        connection.close()


def test_enrollment_entry_has_both_deadlines_and_no_token(world):
    state, _, _, worker = world
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    [item] = _items(state)
    assert item["severity"] == "warning"
    assert item["credential_id"] == worker["credential_id"]
    assert item["not_after"] == _z(NOW + 22 * HOUR)
    assert item["deadline"] == "not_after"
    assert item["seconds_remaining"] == 22 * 3600
    assert item["approved_build_identifier"] == "test-executor"
    assert TOKEN not in json.dumps(item)


def test_other_tenant_retired_and_revoked_workers_are_not_listed(world):
    state, _, _, worker = world
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    assert _items(state, "org_other") == []
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute("UPDATE worker_registry SET lifecycle_state='retired'")
    assert _items(state) == []
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute("UPDATE worker_registry SET lifecycle_state='ready'")
        connection.execute(
            "UPDATE credentials SET revoked_at=? WHERE id=?", (_z(NOW), worker["credential_id"])
        )
    assert _items(state) == []


def test_long_expired_enrollments_drop_out_of_the_list(world):
    state, _, _, worker = world
    _set(state, worker["credential_id"], NOW - 10 * DAY, NOW - 9 * DAY)
    assert _items(state) == []
    _set(state, worker["credential_id"], NOW - 8 * DAY, NOW - 7 * DAY + HOUR)
    [item] = _items(state)
    assert item["severity"] == "expired"


def test_credential_health_route_and_operator_alerts(world):
    state, client, owner, worker = world
    now = datetime.now(UTC)
    _set(state, worker["credential_id"], now - 6 * DAY - 20 * HOUR, now + 3 * HOUR)
    body = client.get("/credential-health", headers=owner).json()
    workers = body["worker_enrollments"]
    assert workers["worst_severity"] == "critical"
    assert workers["critical_count"] == 1
    assert (workers["warn_seconds"], workers["critical_seconds"]) == (86400, 21600)
    assert workers["items"][0]["credential_id"] == worker["credential_id"]
    assert TOKEN not in json.dumps(body)
    health = client.get("/operator/health", headers=owner).json()
    codes = {alert["code"]: alert["severity"] for alert in health["alerts"]}
    assert codes["worker_enrollment_expiring_critical"] == "critical"
    assert health["worker_enrollments"]["critical_count"] == 1
    _set(state, worker["credential_id"], now - 6 * DAY - 2 * HOUR, now + 20 * HOUR)
    codes = {a["code"] for a in client.get("/operator/health", headers=owner).json()["alerts"]}
    assert "worker_enrollment_expiring" in codes
    assert "worker_enrollment_expiring_critical" not in codes


def test_worker_cannot_read_credential_health(world):
    _, client, _, _ = world
    response = client.get("/credential-health", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code in {401, 403}


def _events(state: Path) -> list[dict]:
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        rows = connection.execute(
            "SELECT payload_json FROM operator_audit_events WHERE event_type=? ORDER BY cursor",
            (weh.EVENT_TYPE,),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_scan_records_each_crossing_once(world):
    state, _, _, worker = world
    database = state / "tessera.sqlite3"
    _set(state, worker["credential_id"], NOW - DAY, NOW + 20 * HOUR)
    assert weh.scan_all(database, NOW) == 0  # ok: nothing to record
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    assert weh.scan_all(database, NOW) == 1
    assert weh.scan_all(database, NOW + HOUR) == 0  # same severity and deadline: once
    assert weh.scan_all(database, NOW + 17 * HOUR) == 1  # crossed into critical
    assert weh.scan_all(database, NOW + 23 * HOUR) == 1  # and then expired
    events = _events(state)
    assert [e["severity"] for e in events] == ["warning", "critical", "expired"]
    assert all(e["credential_id"] == worker["credential_id"] for e in events)
    assert TOKEN not in json.dumps(events)


def test_scan_events_are_visible_on_the_operator_audit_feed(world):
    state, client, owner, worker = world
    now = datetime.now(UTC)
    _set(state, worker["credential_id"], now - 6 * DAY - 2 * HOUR, now + 20 * HOUR)
    assert weh.scan_all(state / "tessera.sqlite3") == 1
    events = client.get("/operator/audit", headers=owner).json()["events"]
    [event] = [e for e in events if e["event_type"] == weh.EVENT_TYPE]
    assert event["payload"]["severity"] == "warning"


def test_failed_scan_records_nothing(world, monkeypatch):
    state, _, _, worker = world
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    real = weh._payload

    def broken(item):
        real(item)
        raise RuntimeError("boom")

    monkeypatch.setattr(weh, "_payload", broken)
    with pytest.raises(RuntimeError):
        weh.scan_all(state / "tessera.sqlite3", NOW)
    assert _events(state) == []


def test_background_scan_disabled_at_zero():
    handle = weh.start_background(Path("unused.sqlite3"), 0)
    assert handle.thread is None
    handle.stop()


def _clone_expired(state: Path, worker: dict, count: int) -> None:
    """``count`` more registered workers whose credentials lapsed a day ago (synthetic rows)."""
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        registry = connection.execute(
            "SELECT * FROM worker_registry WHERE credential_id=?", (worker["credential_id"],)
        ).fetchone()
        columns = [d[0] for d in connection.execute("SELECT * FROM worker_registry").description]
        credential = connection.execute(
            "SELECT * FROM credentials WHERE id=?", (worker["credential_id"],)
        ).fetchone()
        ccols = [d[0] for d in connection.execute("SELECT * FROM credentials").description]
        principal = connection.execute(
            "SELECT * FROM principals WHERE id=?", (worker["principal_id"],)
        ).fetchone()
        pcols = [d[0] for d in connection.execute("SELECT * FROM principals").description]
        for n in range(count):
            pid, cid, rid = f"principal_x{n:04d}", f"credential_x{n:04d}", f"worker_x{n:04d}"
            p = dict(zip(pcols, principal, strict=True)) | {"id": pid, "token_hash": f"h{n}"}
            c = dict(zip(ccols, credential, strict=True)) | {
                "id": cid,
                "principal_id": pid,
                "created_at": _z(NOW - 3 * DAY),
                "expires_at": _z(NOW - DAY),
            }
            r = dict(zip(columns, registry, strict=True)) | {
                "id": rid,
                "worker_principal_id": pid,
                "credential_id": cid,
            }
            for table, row in (("principals", p), ("credentials", c), ("worker_registry", r)):
                connection.execute(
                    f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                    tuple(row.values()),
                )


def test_more_than_the_cap_of_expired_never_hides_a_live_warning(world):
    state, client, owner, worker = world
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    _clone_expired(state, worker, weh.MAX_ITEMS + 5)
    items = _items(state)
    assert len(items) == weh.MAX_ITEMS + 6  # uncapped for counting and recording
    summary = weh.summarize(items)
    assert summary["warning_count"] == 1 and summary["expired_count"] == weh.MAX_ITEMS + 5
    assert summary["total_count"] == weh.MAX_ITEMS + 6 and summary["omitted_count"] == 6
    assert len(summary["items"]) == weh.MAX_ITEMS
    assert summary["items"][0]["credential_id"] == worker["credential_id"]  # live first
    codes = {a["code"] for a in weh.alerts(summary)}
    assert {"worker_enrollment_expiring", "worker_enrollment_expired"} <= codes
    assert weh.scan_all(state / "tessera.sqlite3", NOW) == weh.MAX_ITEMS + 6
    severities = [e["severity"] for e in _events(state)]
    assert severities.count("warning") == 1


def test_scan_memory_skips_the_audit_read_and_a_fresh_scanner_still_dedupes(world, monkeypatch):
    state, _, _, worker = world
    database = state / "tessera.sqlite3"
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    seen: dict = {}
    assert weh.scan_all(database, NOW, seen) == 1
    reads = []
    real = weh._recorded_keys
    monkeypatch.setattr(weh, "_recorded_keys", lambda *a, **k: reads.append(k) or real(*a, **k))
    assert weh.scan_all(database, NOW + HOUR, seen) == 0
    assert reads == []  # steady state: no audit-table read at all
    assert weh.scan_all(database, NOW + HOUR, {}) == 0  # a restarted scanner reads, still once
    assert reads and len(_events(state)) == 1


def test_an_event_written_between_the_unlocked_read_and_the_lock_is_not_duplicated(
    world, monkeypatch
):
    state, _, _, worker = world
    database = state / "tessera.sqlite3"
    _set(state, worker["credential_id"], NOW - 6 * DAY - 2 * HOUR, NOW + 20 * HOUR)
    real = weh._recorded_keys
    raced = []

    def racing(connection, org_id, *, after=0, upto=None):
        found = real(connection, org_id, after=after, upto=upto)
        if upto is not None and not raced:  # the unlocked read; another scanner records now
            raced.append(True)
            assert weh.scan_all(database, NOW) == 1
        return found

    monkeypatch.setattr(weh, "_recorded_keys", racing)
    connection = _connect(database)
    try:
        assert weh.record_expiring(connection, "org_local", NOW, set()) == []
    finally:
        connection.close()
    assert raced and len(_events(state)) == 1


def test_background_scan_runs_once_at_start(world):
    state, _, _, worker = world
    now = datetime.now(UTC)
    _set(state, worker["credential_id"], now - 6 * DAY - 2 * HOUR, now + 20 * HOUR)
    handle = weh.start_background(state / "tessera.sqlite3", 3600)
    try:
        for _ in range(100):
            if _events(state):
                break
            handle.stop_event.wait(0.05)
    finally:
        handle.stop()
    assert len(_events(state)) == 1
