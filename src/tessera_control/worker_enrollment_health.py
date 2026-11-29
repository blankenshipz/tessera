"""Expiry of registered worker enrollments: metadata only, never a token (ADR 0240).

A worker credential (an executor enrollment, a development poller) authenticates only until the
earlier of its current ``expires_at`` (issued and renewed at most 24 h ahead) and its hard bound,
issue + ``MAX_WORKER_CREDENTIAL_LIFETIME`` (seven days, never renewable; ``store.py``). Past
either, control answers 401 and the worker stops. This module turns the credential rows of every
registered, unretired, unrevoked worker into one entry with both deadlines and a severity:

* ``critical``: the hard bound is at most ``CRITICAL_SECONDS`` (6 h) away, or the renewable
  expiry is at most 6 h away before the hard bound (renewals stopped);
* ``warning``: the hard bound is at most ``WARN_SECONDS`` (24 h) away;
* ``expired``: control no longer accepts it (either deadline passed, or an expiry is unreadable);
* ``ok`` otherwise.

The renewable expiry alone never warns: it is always within 24 h by construction. Entries are
read per organization (the caller's tenant). ``scan_all`` records one
``worker_enrollment.expiring`` operator audit event per credential, severity and deadline (see
``record_expiring``), so a listener following ``/operator/audit`` acts once.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .store import MAX_WORKER_CREDENTIAL_LIFETIME, _parse_utc

WARN_SECONDS = 24 * 3600
CRITICAL_SECONDS = 6 * 3600
# An expired enrollment is still listed this long after it lapsed (then only its stale
# registration shows, through the heartbeat alert), so the list stays bounded.
EXPIRED_VISIBLE_SECONDS = 7 * 24 * 3600
MAX_ITEMS = 200
SEVERITIES = ("ok", "warning", "critical", "expired")
_RANK = {severity: rank for rank, severity in enumerate(SEVERITIES)}
# Display order: a live enrollment that still needs action comes before a dead one, so the
# MAX_ITEMS cap can never push a live warning out of the returned items (counts use them all).
_ORDER = {"critical": 0, "warning": 1, "expired": 2, "ok": 3}
EVENT_TYPE = "worker_enrollment.expiring"
SCAN_SECONDS = 300.0


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _when(value: Any) -> datetime | None:
    try:
        return _parse_utc(value) if isinstance(value, str) else None
    except ValueError:
        return None


def classify(
    issued_at: datetime | None, expires_at: datetime | None, now: datetime
) -> tuple[str, str, datetime | None, str | None]:
    """(severity, reason, deadline, bound): the deadline that decides it and its kind."""
    if issued_at is None or expires_at is None:
        return "expired", "an expiry is unreadable; control refuses this credential", None, None
    not_after = issued_at + MAX_WORKER_CREDENTIAL_LIFETIME
    to_cap = (not_after - now).total_seconds()
    to_expiry = (expires_at - now).total_seconds()
    if to_expiry <= 0 and expires_at <= not_after:
        # The earlier deadline is the moment control stopped accepting it.
        return "expired", "the credential expired without renewal", expires_at, "expires_at"
    if to_cap <= 0:
        return "expired", "the seven-day bound passed; enroll a replacement", not_after, "not_after"
    if to_cap <= CRITICAL_SECONDS:
        return (
            "critical",
            f"the seven-day bound is {int(to_cap)} seconds away; enroll a replacement",
            not_after,
            "not_after",
        )
    if expires_at < not_after and to_expiry <= CRITICAL_SECONDS:
        return (
            "critical",
            f"expires in {int(to_expiry)} seconds and was not renewed",
            expires_at,
            "expires_at",
        )
    if to_cap <= WARN_SECONDS:
        return (
            "warning",
            f"the seven-day bound is {int(to_cap)} seconds away; enroll a replacement",
            not_after,
            "not_after",
        )
    return "ok", f"renewable until {_utc(not_after)}", not_after, "not_after"


def enrollments(
    connection: sqlite3.Connection, org_id: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Every entry (uncapped) for registered, unretired workers of ``org_id`` with an unrevoked
    credential: live critical, then warning, then expired, then ok."""
    when = now or datetime.now(UTC)
    rows = connection.execute(
        """SELECT c.id AS credential_id, c.created_at, c.expires_at, r.id AS registration_id,
        r.worker_principal_id, r.project_id, r.approved_build_identifier, r.trust_class,
        r.region, r.lifecycle_state, r.last_seen_at,
        (SELECT MAX(w.renewed_at) FROM worker_credential_renewals w
         WHERE w.credential_id = c.id) AS last_renewed_at
        FROM worker_registry r
        JOIN credentials c ON c.id = r.credential_id AND c.principal_id = r.worker_principal_id
        JOIN principals p ON p.id = c.principal_id
        WHERE r.org_id = ? AND p.org_id = ? AND c.kind = 'worker'
        AND r.lifecycle_state != 'retired' AND c.revoked_at IS NULL AND p.revoked_at IS NULL""",
        (org_id, org_id),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        issued, expires = _when(row["created_at"]), _when(row["expires_at"])
        severity, reason, deadline, bound = classify(issued, expires, when)
        remaining = None if deadline is None else int((deadline - when).total_seconds())
        if severity == "expired" and remaining is not None and -remaining > EXPIRED_VISIBLE_SECONDS:
            continue
        not_after = None if issued is None else issued + MAX_WORKER_CREDENTIAL_LIFETIME
        items.append(
            {
                "credential_id": row["credential_id"],
                "worker_principal_id": row["worker_principal_id"],
                "registration_id": row["registration_id"],
                "project_id": row["project_id"],
                "approved_build_identifier": row["approved_build_identifier"],
                "trust_class": row["trust_class"],
                "region": row["region"],
                "lifecycle_state": row["lifecycle_state"],
                "issued_at": row["created_at"],
                "expires_at": row["expires_at"],
                "not_after": None if not_after is None else _utc(not_after),
                "last_renewed_at": row["last_renewed_at"],
                "last_seen_at": row["last_seen_at"],
                "severity": severity,
                "deadline": bound,
                "deadline_at": None if deadline is None else _utc(deadline),
                "seconds_remaining": remaining,
                "reason": reason,
            }
        )
    items.sort(key=_sort_key)
    return items


def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
    remaining = item["seconds_remaining"]
    # Within a severity: soonest first; expired: most recently lapsed first.
    order = 0 if remaining is None else (-remaining if item["severity"] == "expired" else remaining)
    return (_ORDER[item["severity"]], order, item["credential_id"])


def summarize(items: list[dict[str, Any]], limit: int = MAX_ITEMS) -> dict[str, Any]:
    """Counts and the worst severity over every entry; only the returned ``items`` are capped."""
    worst = max((i["severity"] for i in items), key=_RANK.__getitem__, default="ok")
    shown = sorted(items, key=_sort_key)[:limit]
    return {
        "worst_severity": worst,
        "warning_count": sum(1 for i in items if i["severity"] == "warning"),
        "critical_count": sum(1 for i in items if i["severity"] == "critical"),
        "expired_count": sum(1 for i in items if i["severity"] == "expired"),
        "total_count": len(items),
        "omitted_count": len(items) - len(shown),
        "warn_seconds": WARN_SECONDS,
        "critical_seconds": CRITICAL_SECONDS,
        "items": shown,
    }


def alerts(summary: dict[str, Any]) -> list[dict[str, str]]:
    """Operator health alerts for the summary (codes and severities only)."""
    found: list[dict[str, str]] = []
    if summary["expired_count"]:
        found.append({"code": "worker_enrollment_expired", "severity": "critical"})
    if summary["critical_count"]:
        found.append({"code": "worker_enrollment_expiring_critical", "severity": "critical"})
    elif summary["warning_count"]:
        found.append({"code": "worker_enrollment_expiring", "severity": "warning"})
    return found


def _payload(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item[key]
        for key in (
            "credential_id",
            "worker_principal_id",
            "registration_id",
            "severity",
            "deadline",
            "deadline_at",
            "seconds_remaining",
            "not_after",
            "expires_at",
            "reason",
        )
    }


def _key(item: dict[str, Any]) -> tuple[Any, Any, Any]:
    return (item["credential_id"], item["severity"], item["deadline_at"])


def _recorded_keys(
    connection: sqlite3.Connection, org_id: str, *, after: int = 0, upto: int | None = None
) -> set[tuple[Any, Any, Any]]:
    bound = "" if upto is None else " AND cursor <= ?"
    rows = connection.execute(
        """SELECT json_extract(payload_json, '$.credential_id') AS credential_id,
        json_extract(payload_json, '$.severity') AS severity,
        json_extract(payload_json, '$.deadline_at') AS deadline_at
        FROM operator_audit_events WHERE org_id = ? AND cursor > ?"""
        + bound
        + " AND event_type = ?",
        (org_id, after, *(() if upto is None else (upto,)), EVENT_TYPE),
    ).fetchall()
    return {(r["credential_id"], r["severity"], r["deadline_at"]) for r in rows}


def record_expiring(
    connection: sqlite3.Connection,
    org_id: str,
    now: datetime | None = None,
    seen: set[tuple[Any, Any, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Record one audit event per (credential, severity, deadline) not yet recorded.

    ``seen`` (the scanner's memory) holds keys already known to be recorded, so a steady state
    reads nothing from the audit table. A new candidate is first checked against the audit
    events up to the current last cursor, read outside the write lock; then, inside one
    ``BEGIN IMMEDIATE`` transaction, the entries are re-read, only the events after that cursor
    (a range of the ``(org_id, cursor)`` index) are re-checked, and the new events inserted. So
    the long read never holds the write lock and two scanners never record one crossing twice.
    Returns the payloads recorded by this call.
    """
    from .store import utc_now

    known = set() if seen is None else seen
    pending = [i for i in enrollments(connection, org_id, now) if i["severity"] != "ok"]
    if not any(_key(i) not in known for i in pending):
        return []
    upto = connection.execute(
        "SELECT COALESCE(MAX(cursor), 0) FROM operator_audit_events WHERE org_id = ?", (org_id,)
    ).fetchone()[0]
    known |= _recorded_keys(connection, org_id, upto=upto)
    if not any(_key(i) not in known for i in pending):
        return []
    recorded: list[dict[str, Any]] = []
    connection.execute("BEGIN IMMEDIATE")
    try:
        known |= _recorded_keys(connection, org_id, after=upto)
        for item in enrollments(connection, org_id, now):
            if item["severity"] == "ok" or _key(item) in known:
                continue
            payload = _payload(item)
            connection.execute(
                """INSERT INTO operator_audit_events
                (org_id, project_id, event_type, decision, actor_principal_id, correlation_id,
                 causation_id, created_at, payload_json)
                VALUES (?, ?, ?, 'allowed', NULL, NULL, NULL, ?, ?)""",
                (
                    org_id,
                    item["project_id"],
                    EVENT_TYPE,
                    utc_now(),
                    json.dumps(payload, separators=(",", ":"), sort_keys=True),
                ),
            )
            recorded.append(payload)
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    known.update(_key(p) for p in recorded)
    return recorded


def scan_all(
    database_path: Path,
    now: datetime | None = None,
    seen: dict[str, set[tuple[Any, Any, Any]]] | None = None,
) -> int:
    """One pass over every organization; the number of events recorded. ``seen`` is the
    scanner's per-organization memory of recorded keys (in memory only)."""
    from .store import _connect

    memory = {} if seen is None else seen
    connection = _connect(database_path)
    try:
        orgs = [row["id"] for row in connection.execute("SELECT id FROM organizations ORDER BY id")]
        return sum(
            len(record_expiring(connection, org_id, now, memory.setdefault(org_id, set())))
            for org_id in orgs
        )
    finally:
        connection.close()


@dataclass
class ScanHandle:
    thread: threading.Thread | None
    stop_event: threading.Event

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)


def start_background(database_path: Path, interval_seconds: float = SCAN_SECONDS) -> ScanHandle:
    """A daemon pass at start, then every ``interval_seconds`` (0 disables); a failed pass is
    retried at the next one."""
    stop = threading.Event()
    if interval_seconds <= 0:
        return ScanHandle(None, stop)
    seen: dict[str, set[tuple[Any, Any, Any]]] = {}

    def loop() -> None:
        while not stop.is_set():
            try:
                scan_all(database_path, seen=seen)
            except Exception:  # noqa: BLE001 - never crash the service; nothing secret to log
                pass
            if stop.wait(interval_seconds):
                break

    thread = threading.Thread(target=loop, name="worker-enrollment-scan", daemon=True)
    thread.start()
    return ScanHandle(thread, stop)
