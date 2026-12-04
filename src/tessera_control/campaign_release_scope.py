"""Free a finished campaign's input releases so a fresh attempt can use the same snapshot.

A campaign's runner holds one active ``snapshot_releases`` row per (snapshot, worker) for
its attempts, and the unique active index means a second campaign on the same snapshot is
refused while that row is active. A campaign that is finished or can no longer run
anything (terminal, blocked or paused with every attempt settled) has no use for the
release, so it is revoked in the same transaction as the state change that made it idle,
with a ``campaign.release_freed`` event saying the system released it, why, for which
campaign and which snapshot digest.

Fail closed: a release is freed only when no attempt of ANY campaign that uses it is still
live (in flight, ``unknown``, or with a grant whose cost is not settled) and no execution
grant issued against it is unresolved. A release no campaign attempt used (a person's own
release) is never touched here. A release that stays held is refused to other campaigns as
before; the refusal names the holding campaign and the release expiry only to the same
organization.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from typing import Any

# Campaign statuses in which the runner will not use a release again without first
# creating a new one: terminal, blocked (only a person or settlement moves it on) and paused
# (a resumed campaign issues a fresh release for any new attempt).
IDLE_CAMPAIGN = (
    "succeeded",
    "stopped",
    "failed",
    "cancelled",
    "blocked",
    "paused_delegation_lapsed",
)
# Attempt statuses whose run can no longer use its input. ``unknown`` is not one of them: the
# run may still be live.
SETTLED_ATTEMPT = (
    "succeeded",
    "failed_transient",
    "failed_permanent",
    "refused_budget",
    "cancelled",
)
SWEEP_LIMIT = 50

EventWriter = Callable[[sqlite3.Connection, Mapping[str, Any], str, dict[str, Any]], None]


def _in(values: tuple[str, ...]) -> str:
    return ",".join(f"'{value}'" for value in values)


def release_still_needed(connection: sqlite3.Connection, release_id: str) -> bool:
    """True while any attempt (any campaign) or unresolved grant may still use the release."""
    live_attempt = connection.execute(
        f"""SELECT 1 FROM campaign_stage_attempts WHERE release_id=? AND
        (status NOT IN ({_in(SETTLED_ATTEMPT)})
         OR (grant_id IS NOT NULL AND settled_cents IS NULL)) LIMIT 1""",
        (release_id,),
    ).fetchone()
    if live_attempt is not None:
        return True
    live_grant = connection.execute(
        """SELECT 1 FROM execution_grants WHERE snapshot_release_id=?
        AND status IN ('active','cancel_requested') LIMIT 1""",
        (release_id,),
    ).fetchone()
    return live_grant is not None


def free_idle_campaign_releases(
    connection: sqlite3.Connection,
    campaign_id: str,
    *,
    trigger: str,
    now: str,
    record_event: EventWriter,
    steering_paused: bool = False,
) -> list[dict[str, Any]]:
    """Revoke this campaign's releases nothing still needs, in the caller's transaction.

    ``steering_paused`` lets a ``running`` campaign whose steering pause is set (ADR 0061)
    count as idle (ADR 0167); the reason recorded is then ``paused``.

    ``trigger`` names what freed it (the campaign's own transition or the reconcile sweep);
    the reason recorded is the campaign's status as of this transaction."""
    campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if campaign is None:
        return []
    if campaign["status"] not in IDLE_CAMPAIGN and not (
        steering_paused and campaign["status"] == "running"
    ):
        return []
    reason = campaign["status"] if campaign["status"] in IDLE_CAMPAIGN else "paused"
    releases = connection.execute(
        """SELECT r.* FROM snapshot_releases r WHERE r.status='active' AND EXISTS
        (SELECT 1 FROM campaign_stage_attempts a WHERE a.campaign_id=? AND a.release_id=r.id)
        ORDER BY r.id""",
        (campaign_id,),
    ).fetchall()
    freed: list[dict[str, Any]] = []
    for release in releases:
        if release_still_needed(connection, release["id"]):
            continue
        updated = connection.execute(
            """UPDATE snapshot_releases SET status='revoked', revision=revision+1, revoked_at=?
            WHERE id=? AND status='active' AND revision=?""",
            (now, release["id"], release["revision"]),
        ).rowcount
        if not updated:
            continue
        item = {
            "release_id": release["id"],
            "snapshot_id": release["snapshot_id"],
            "snapshot_digest": release["digest"],
            "released_by": "system",
            "trigger": trigger,
            "reason": reason,
            "release_expires_at": release["expires_at"],
            "automatic": True,
            "credited_to": "campaign_runner",
        }
        record_event(connection, dict(campaign), "campaign.release_freed", item)
        freed.append({"campaign_id": campaign_id, **item})
    return freed


def idle_holders(
    connection: sqlite3.Connection, *, after: str | None = None, limit: int = SWEEP_LIMIT
) -> tuple[list[str], str | None]:
    """Idle campaigns that still hold an active release (the reconcile sweep's work list).

    Returns at most ``limit`` campaign ids after ``after``, in id order, and the cursor for
    the next pass: the last id of a full window, or ``None`` once the window comes up short,
    so the sweep wraps around and every holder is visited within a bounded number of passes."""
    ids = [
        row["campaign_id"]
        for row in connection.execute(
            f"""SELECT DISTINCT a.campaign_id FROM snapshot_releases r
            JOIN campaign_stage_attempts a ON a.release_id=r.id
            JOIN campaigns c ON c.id=a.campaign_id
            WHERE r.status='active' AND c.status IN ({_in(IDLE_CAMPAIGN)})
            AND a.campaign_id > ? ORDER BY a.campaign_id LIMIT ?""",
            (after or "", limit),
        )
    ]
    return ids, (ids[-1] if ids and len(ids) >= limit else None)


def holder_refusal(
    connection: sqlite3.Connection, release: Mapping[str, Any], requester_org_id: str
) -> str:
    """The refusal for a release another campaign (or a person) holds.

    Names the holding campaign only within the same organization; otherwise only that the
    snapshot is held and until when."""
    holder = connection.execute(
        """SELECT c.id, c.org_id FROM campaign_stage_attempts a
        JOIN campaigns c ON c.id=a.campaign_id WHERE a.release_id=?
        ORDER BY a.created_at, a.id LIMIT 1""",
        (release["id"],),
    ).fetchone()
    until = release["expires_at"]
    if holder is None:
        return f"a human release of this snapshot is active until {until}"
    if holder["org_id"] != requester_org_id:
        return f"the input snapshot is held until {until}"
    return f"the input snapshot is held by campaign {holder['id']} until {until}"


RELEASE_WAITING_EVENT = "campaign.stage_waiting_release"
# Triggers of a ``campaign.release_freed`` written because the campaign was paused.
PAUSE_RELEASE_TRIGGERS = ("campaign_paused", "paused_campaign_release")


def freed_by_pause(connection: sqlite3.Connection, campaign: Mapping[str, Any], snapshot_id: str):
    """True when this campaign's release of ``snapshot_id`` was given back because it was
    paused (ADR 0167): its next attempt then waits for the snapshot instead of failing."""
    marks = ",".join("?" for _ in PAUSE_RELEASE_TRIGGERS)
    return (
        connection.execute(
            f"""SELECT 1 FROM events WHERE project_id=? AND event_type='campaign.release_freed'
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.snapshot_id')=?
            AND json_extract(payload_json,'$.trigger') IN ({marks}) LIMIT 1""",
            (campaign["project_id"], campaign["id"], snapshot_id, *PAUSE_RELEASE_TRIGGERS),
        ).fetchone()
        is not None
    )


def release_waiters_ahead(
    connection: sqlite3.Connection, project_id: str, snapshot_id: str, attempt: Mapping[str, Any]
) -> int:
    """Attempts queued for ``snapshot_id`` before ``attempt`` (fair FIFO, like grant slots).

    A waiter is a reserved attempt of a running, unpaused campaign on the same snapshot that
    was refused the release (``campaign.stage_waiting_release`` carries its ``attempt_id``).

    The set of attempt ids that ever waited is read ONCE in a single pass over that event type
    (the events table is indexed only by (project_id, cursor) and (event_type, cursor), so a
    correlated lookup per candidate re-scanned the type for every candidate while the writer
    lock was held) and intersected with the candidates."""
    candidates = [
        row["id"]
        for row in connection.execute(
            """SELECT w.id AS id FROM campaign_stage_attempts w
            JOIN campaigns wc ON wc.id=w.campaign_id
            JOIN campaign_stages ws ON ws.campaign_id=w.campaign_id AND ws.stage_key=w.stage_key
            WHERE wc.project_id=? AND ws.input_snapshot_id=? AND wc.status IN ('running','stopping')
            AND w.id<>? AND w.status='reserved' AND w.release_id IS NULL
            AND (w.created_at < ? OR (w.created_at = ? AND w.id < ?))
            AND NOT EXISTS (SELECT 1 FROM campaign_steering s
                WHERE s.campaign_id=w.campaign_id AND s.paused=1)""",
            (
                project_id,
                snapshot_id,
                attempt["id"],
                attempt["created_at"],
                attempt["created_at"],
                attempt["id"],
            ),
        )
    ]
    if not candidates:
        return 0
    wanted = set(candidates)
    waited = {
        row["a"]
        for row in connection.execute(
            """SELECT DISTINCT json_extract(payload_json, '$.attempt_id') AS a FROM events
            WHERE project_id=? AND event_type=?""",
            (project_id, RELEASE_WAITING_EVENT),
        )
    }
    return len(wanted & waited)


PAGE_ROWS = 2000


def type_pages(
    reader: sqlite3.Connection, event_type: str, after: int, upto: int, size: int = PAGE_ROWS
) -> Iterator[tuple[int, int]]:
    """Cursor ranges ``(low, high]`` covering ``(after, upto]``, each holding at most ``size``
    events of ``event_type`` (keyset paging on the (event_type, cursor) index).

    Every range is found by its own autocommit statement, so the caller can read each one as a
    separate short statement and no read transaction spans the scan. The ranges are contiguous
    and exhaustive: the last one ends at ``upto``."""
    low = after
    while low < upto:
        row = reader.execute(
            """SELECT MAX(cursor) AS c FROM (SELECT cursor FROM events
            WHERE event_type=? AND cursor>? AND cursor<=? ORDER BY cursor LIMIT ?)""",
            (event_type, low, upto, size),
        ).fetchone()
        if row["c"] is None or row["c"] >= upto:
            yield low, upto
            return
        yield low, row["c"]
        low = row["c"]


_SIMPLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CACHE_LIMIT = 200_000


class EmitIndex:
    """Accelerator for ``emit_once``: which (event type, match) a campaign already emitted.

    The events table is indexed only by (project_id, cursor) and (event_type, cursor), so the
    exact check ``json_extract(...) IS ?`` scans the whole event type under the writer lock.
    This keeps, per (project, event type, campaign), the payloads of events that were COMMITTED
    when read, plus the newest cursor of that read (the watermark). It is read through a
    separate read-only snapshot connection (never the writer's transaction), so it never holds
    anything an uncommitted or rolled-back write could poison. A hit is confirmed by primary key
    inside the caller's transaction; a miss is re-checked there for events with cursor >
    watermark only (a short indexed range: the caller's own uncommitted writes). A cold or
    invalid cache falls back to the exact full query, so it only ever speeds things up."""

    def __init__(self, database_path: Any) -> None:
        self.database_path = database_path
        self._entries: dict[tuple[str, str, str], tuple[int, list[tuple[int, dict]]]] = {}
        self._size = 0

    @staticmethod
    def _exact_clauses(match: Mapping[str, Any]) -> str:
        return " AND ".join(f"json_extract(payload_json, '$.{name}') IS ?" for name in match)

    @staticmethod
    def _cacheable(match: Mapping[str, Any]) -> bool:
        return all(
            _SIMPLE_NAME.fullmatch(name) and (value is None or isinstance(value, str | int | float))
            for name, value in match.items()
        )

    def warm(self, project_id: str, event_type: str, campaign_id: str) -> None:
        """Fill a cold entry (one full read of the type) before the caller takes the lock."""
        if (project_id, event_type, campaign_id) not in self._entries:
            self.refresh(project_id, event_type, campaign_id)

    def refresh(self, project_id: str, event_type: str, campaign_id: str) -> None:
        """Read the committed events newer than the watermark, in short autocommit pages.

        No transaction is held across statements: in rollback-journal mode an open read
        transaction blocks every writer from committing, so each page is its own short read
        (``PAGE_ROWS`` events of the type at most). ``top`` is read first; every page covers
        ``(last, hi]`` with ``hi <= top``, and the watermark becomes ``top`` only after the
        whole range was read, so a cursor range is never marked seen unless it was read. An
        event committed while paging has cursor > ``top`` and is left to the caller's in-lock
        range check (and the next refresh)."""
        from .store import _connect

        key = (project_id, event_type, campaign_id)
        watermark, rows = self._entries.get(key, (0, []))
        reader = _connect(self.database_path)
        added: list[tuple[int, dict]] = []
        try:
            top = reader.execute(
                "SELECT COALESCE(MAX(cursor), 0) AS c FROM events WHERE project_id=?",
                (project_id,),
            ).fetchone()["c"]
            if top < watermark:  # state was replaced by an older one: start over
                watermark, rows = 0, []
                self._size -= len(self._entries.pop(key, (0, []))[1])
            for low, high in type_pages(reader, event_type, watermark, top):
                fetched = reader.execute(
                    """SELECT cursor, payload_json FROM events WHERE event_type=? AND cursor>?
                    AND cursor<=? AND +project_id=?
                    AND json_extract(payload_json, '$.campaign_id') = ? ORDER BY cursor""",
                    (event_type, low, high, project_id, campaign_id),
                ).fetchall()
                for row in fetched:
                    try:
                        payload = json.loads(row["payload_json"])
                    except ValueError:
                        continue
                    if isinstance(payload, dict):
                        added.append((int(row["cursor"]), payload))
                if self._size + len(added) > _CACHE_LIMIT:
                    break
        finally:
            reader.close()
        if self._size + len(added) > _CACHE_LIMIT:
            # Too much to hold: forget everything and let callers use the exact query.
            self._entries.clear()
            self._size = 0
            return
        self._entries[key] = (top, rows + added)
        self._size += len(added)

    @staticmethod
    def _equal(stored: Any, wanted: Any) -> bool | None:
        """None when the stored value cannot be compared as SQLite would (nested JSON)."""
        if isinstance(stored, dict | list):
            return None
        if isinstance(stored, bool):
            stored = int(stored)
        if isinstance(wanted, bool):
            wanted = int(wanted)
        if stored is None or wanted is None:
            return stored is None and wanted is None
        if isinstance(stored, str) != isinstance(wanted, str):
            return False
        return stored == wanted

    def _cached_hit(
        self, key: tuple[str, str, str], match: Mapping[str, Any]
    ) -> tuple[int, bool] | None:
        """(cursor, True) for a cached hit, (0, False) for a clean cached miss, None when the
        cache cannot answer exactly.

        The caller confirms a hit by (cursor, project_id, event_type) alone. That is sound
        because cursors are AUTOINCREMENT and the log is append-only: a restore goes into a new
        state directory and compaction needs the service stopped, so a cursor never changes
        meaning under a live process."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        for cursor, payload in entry[1]:
            verdicts = [self._equal(payload.get(name), value) for name, value in match.items()]
            if None in verdicts:
                return None
            if all(verdicts):
                return cursor, True
        return 0, False

    def seen(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        event_type: str,
        campaign_id: str,
        match: Mapping[str, Any],
    ) -> bool:
        """True when this campaign already has an ``event_type`` event matching ``match``."""
        clauses = self._exact_clauses(match)
        base = (project_id, event_type, campaign_id)
        if not self._cacheable(match):
            return self._exact(connection, base, clauses, match, 0)
        key = base
        verdict = self._cached_hit(key, match)
        if verdict is not None and verdict[1]:
            confirmed = connection.execute(
                "SELECT 1 FROM events WHERE cursor=? AND project_id=? AND event_type=?",
                (verdict[0], project_id, event_type),
            ).fetchone()
            if confirmed is not None:
                return True
            self._entries.pop(key, None)  # the log changed under us: do not trust the cache
            return self._exact(connection, base, clauses, match, 0)
        if verdict is None or not verdict[1]:
            self.refresh(*key)
            verdict = self._cached_hit(key, match)
            if verdict is not None and verdict[1]:
                return True
        entry = self._entries.get(key)
        if verdict is None or entry is None:
            return self._exact(connection, base, clauses, match, 0)
        # Clean miss on committed events: only the caller's own newer writes remain.
        return self._exact(connection, base, clauses, match, entry[0])

    @staticmethod
    def _exact(connection, base, clauses, match, after: int) -> bool:
        project_id, event_type, campaign_id = base
        return (
            connection.execute(
                f"""SELECT 1 FROM events WHERE project_id=? AND event_type=? AND cursor>?
                AND json_extract(payload_json, '$.campaign_id') = ? AND {clauses} LIMIT 1""",
                (project_id, event_type, after, campaign_id, *match.values()),
            ).fetchone()
            is not None
        )
