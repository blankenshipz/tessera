"""Owner alerts for the operator health view: what waits for the owner, and what went quiet.

* ``owner_decision_waiting``: a project's inbox has open items. Snoozed items do not count.
* ``owner_decision_overdue``: open items are past their deadline. Snoozing stops no deadline, so
  snoozed items count here.
* ``agent_unhealthy``: the host that holds an agent's name last reported it parked or failing, or
  has stopped reporting (``reason`` says which).
* ``delegation_expiring``: an active approval delegation ends within ``DELEGATION_WARNING``.
* ``owner_inbox_unavailable``: an inbox source or one of these checks could not be read, so what it
  would show is missing. The subject is its fixed name in this code, never input.

Alerts are the current state, computed on every read. ``alert_delivery`` compares them by
``(code, subject)``, and the subject here is a project, an agent of a project, a delegation or a
source, so a condition that lasts is one alert however often health is read.

An alert carries codes, ids and counts only: never an item's title, question or cost, and no item
or run id, because an agent chooses some of those.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from . import owner_inbox
from .agent_talk import HOST_EVENT, AgentTalkStore, _health, reported_names
from .agent_talk_render import STALE_SECONDS
from .store import _parse_utc, _read_snapshot

_LOG = logging.getLogger(__name__)

DELEGATION_WARNING = timedelta(days=3)
HOST_SILENT = "host_silent"
INSTANCE = "instance"  # the subject for items that belong to no project
# One unbounded code must not push the whole list past what ``alert_delivery`` accepts.
MAX_PER_CODE = 100
_MAX_PAGES = 5


def _alert(code: str, subject: str, project_id: str | None, **fields: Any) -> dict[str, Any]:
    path = "/inbox" if project_id is None else f"/projects/{project_id}/inbox"
    return {"code": code, "severity": "warning", "subject": subject, **fields, "path": path}


def _unavailable(name: str) -> dict[str, Any]:
    """Names the source or check only: why it failed is in control's log."""
    return _alert("owner_inbox_unavailable", name, None)


def _inbox_alerts(store: Any, principal: dict[str, Any]) -> list[dict[str, Any]]:
    waiting: Counter[str | None] = Counter()
    overdue: Counter[str | None] = Counter()
    unavailable: set[str] = set()
    cursor = None
    for _ in range(_MAX_PAGES):
        page = owner_inbox.list_inbox(
            store,
            principal,
            include_snoozed=True,
            cursor=cursor,
            limit=owner_inbox.MAX_LISTED,
            sweep=False,  # health is polled and holds a read transaction: it writes nothing
        )
        for item in page["items"]:
            waiting[item["project_id"]] += item["state"] != "snoozed"
            overdue[item["project_id"]] += item["overdue"]
        unavailable.update(source["source"] for source in page["sources_unavailable"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    alerts = [_unavailable(name) for name in sorted(unavailable)]
    for code, counts in (
        ("owner_decision_waiting", waiting),
        ("owner_decision_overdue", overdue),
    ):
        found = sorted((project or "", count) for project, count in counts.items() if count)
        alerts += [
            _alert(code, project or INSTANCE, project or None, count=count)
            for project, count in found[:MAX_PER_CODE]
        ]
    return alerts


def _agent_alerts(
    store: Any, connection: sqlite3.Connection, actor: dict[str, Any], now: datetime
) -> list[dict[str, Any]]:
    talk = AgentTalkStore(store.database_path.parent)
    alerts: list[dict[str, Any]] = []
    # One snapshot: a host bound meanwhile must not be compared with an older report.
    with _read_snapshot(connection):
        projects = connection.execute(
            "SELECT id FROM projects WHERE org_id=? ORDER BY id", (actor["org_id"],)
        ).fetchall()
        # A name that was only bound to a host has no report, so it cannot be unhealthy yet.
        for project_id in (project["id"] for project in projects):
            names = list(reported_names(connection, actor["org_id"], project_id))
            if not names:
                continue
            # One walk over the project's events for all of its agents.
            known = talk._project_events(connection, actor, project_id, (HOST_EVENT,))
            for agent in names:
                report = talk._latest_report(connection, actor, project_id, agent)
                holder = talk._holder(connection, actor, project_id, agent, known)
                # A released name has no host to be silent, and a new host has not reported yet.
                if report is None or holder != report["host_principal_id"]:
                    continue
                age = (now - _parse_utc(report["reported_at"])).total_seconds()
                reason = HOST_SILENT if age > STALE_SECONDS else _health(report)["condition"]
                if reason is not None:
                    subject = f"{project_id}/{agent}"
                    alerts.append(_alert("agent_unhealthy", subject, project_id, reason=reason))
    return alerts[:MAX_PER_CODE]


def _delegation_alerts(
    connection: sqlite3.Connection, actor: dict[str, Any], now: datetime
) -> list[dict[str, Any]]:
    alerts = []
    for row in connection.execute(
        "SELECT id, project_id, expires_at FROM approval_delegations "
        "WHERE org_id=? AND status='active' ORDER BY id",
        (actor["org_id"],),
    ).fetchall():
        if now < _parse_utc(row["expires_at"]) <= now + DELEGATION_WARNING:
            alerts.append(_alert("delegation_expiring", row["id"], row["project_id"]))
    return alerts[:MAX_PER_CODE]


def alerts(
    store: Any,
    connection: sqlite3.Connection,
    principal: dict[str, Any],
    actor: dict[str, Any],
    now: datetime,
) -> list[dict[str, Any]]:
    """Every owner alert that stands now. Never raises: a check that fails is logged and
    named in an alert of its own, so it neither hides the rest of operator health nor looks like
    nothing is waiting."""
    checks: tuple[tuple[str, Callable[[], list[dict[str, Any]]]], ...] = (
        ("inbox", lambda: _inbox_alerts(store, principal)),
        ("agents", lambda: _agent_alerts(store, connection, actor, now)),
        ("delegations", lambda: _delegation_alerts(connection, actor, now)),
    )
    found: list[dict[str, Any]] = []
    for name, check in checks:
        try:
            found += check()
        except Exception:  # noqa: BLE001 - health must stay readable
            _LOG.warning("Owner alert check %s failed.", name, exc_info=True)
            found.append(_unavailable(name))
    return found


__all__ = ["DELEGATION_WARNING", "HOST_SILENT", "INSTANCE", "MAX_PER_CODE", "alerts"]
