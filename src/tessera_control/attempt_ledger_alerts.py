"""Attempt-ledger refusals at campaign completion stay visible (platform patch 3, ADR 0341).

The runner never lets the ledger wedge a completion: a refusal rolls back only the ledger
writes and appends a ``campaign.attempt_ledger_refused`` event. This module projects those
events, like the other ``/operator/health`` alerts, from durable state; no table of its own.
A campaign's refusal is **open** while the latest of its three ledger events is the
refusal. It closes when the owner repairs it (the idempotent completion hook re-runs and
succeeds: ``campaign.attempt_ledger_repaired``) or acknowledges it with a note
(``campaign.attempt_ledger_refusal_acknowledged``). An open refusal raises the
``attempt_ledger_refused`` health alert and blocks every gate score whose program family the
campaign's run would count in.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .store import Conflict, NotFound, Store

REFUSED_EVENT = "campaign.attempt_ledger_refused"
REPAIRED_EVENT = "campaign.attempt_ledger_repaired"
ACKNOWLEDGED_EVENT = "campaign.attempt_ledger_refusal_acknowledged"
LEDGER_EVENTS = (REFUSED_EVENT, REPAIRED_EVENT, ACKNOWLEDGED_EVENT)
HEALTH_ALERT = "attempt_ledger_refused"
REFUSAL_NOT_OPEN = "refusal_not_open"
LIST_LIMIT = 200

_STATE = {REFUSED_EVENT: "open", REPAIRED_EVENT: "repaired", ACKNOWLEDGED_EVENT: "acknowledged"}


def refusal_states(
    connection: sqlite3.Connection, org_id: str, campaign_id: str | None = None
) -> list[dict[str, Any]]:
    """Per campaign with a ledger refusal: its state from the latest ledger event, newest
    first. ``campaign_id`` narrows it to one campaign."""
    narrow, args = (
        ("", ())
        if campaign_id is None
        else (
            " AND json_extract(payload_json, '$.campaign_id')=?",
            (campaign_id,),
        )
    )
    rows = connection.execute(
        f"""SELECT cursor, event_type, created_at, actor_principal_id, payload_json
        FROM events WHERE org_id=? AND event_type IN (?,?,?){narrow} ORDER BY cursor""",
        (org_id, *LEDGER_EVENTS, *args),
    ).fetchall()
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        cid = payload.get("campaign_id")
        if not isinstance(cid, str):
            continue
        item = found.setdefault(cid, {"campaign_id": cid, "refusals": 0})
        if row["event_type"] == REFUSED_EVENT:
            item["refusals"] += 1
            item["code"] = payload.get("code")
            item["refused_at"] = row["created_at"]
        item["state"] = _STATE[row["event_type"]]
        item["updated_at"] = row["created_at"]
        item["updated_by"] = row["actor_principal_id"]
        if row["event_type"] == ACKNOWLEDGED_EVENT:
            item["note"] = payload.get("note")
    items = [item for item in found.values() if item["refusals"]]
    return sorted(items, key=lambda item: item["updated_at"], reverse=True)


def open_refusals(connection: sqlite3.Connection, org_id: str) -> list[dict[str, Any]]:
    return [item for item in refusal_states(connection, org_id) if item["state"] == "open"]


def _run_sources(spec_json: Any) -> tuple[str | None, list[str]] | None:
    """The module and bound experiments a stored spec names, or ``None`` when it cannot be
    read. The completion hook skips a malformed part; here it makes the whole spec unreadable,
    so that a gate is blocked rather than scored on a guess."""
    try:
        spec = json.loads(spec_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(spec, dict):
        return None
    module_id = spec.get("module_id")
    bindings = spec.get("experiments")
    bindings = [] if bindings is None else bindings
    if not (module_id is None or isinstance(module_id, str)) or not isinstance(bindings, list):
        return None
    experiment_ids = [b.get("experiment_id") if isinstance(b, dict) else None for b in bindings]
    if not all(isinstance(item, str) for item in experiment_ids):
        return None
    return module_id, experiment_ids


def open_family_refusals(connection: sqlite3.Connection, org_id: str, program_id: str) -> list[str]:
    """The campaigns whose completion refusal is open and whose run would count on a program of
    ``program_id``'s family. Their runs may be missing from the family's *N*, so no gate of the
    program is scored meanwhile.

    A campaign's programs are the ones the completion hook (and so a repair) would write to
    now: those enrolling an experiment it binds and those of its module. A campaign whose
    stored spec is missing or cannot be read is listed too, since its programs are unknown. One
    that counts on no program of the family is not listed, including one with no module and no
    enrolled experiment: it adds to no *N*, and repairing it would write nothing here. If a
    later enrollment brings its experiment into the family, it is listed from then on."""
    from .attempt_ledger import campaign_run_targets, family_program_ids

    opened = open_refusals(connection, org_id)
    if not opened:
        return []
    family = set(family_program_ids(connection, program_id))
    found: list[str] = []
    for item in opened:
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=? AND org_id=?",
            (item["campaign_id"], org_id),
        ).fetchone()
        sources = None if row is None else _run_sources(row["spec_json"])
        if sources is None or not family.isdisjoint(campaign_run_targets(connection, *sources)):
            found.append(item["campaign_id"])
    return sorted(found)


def health_section(connection: sqlite3.Connection, org_id: str) -> dict[str, Any]:
    opened = open_refusals(connection, org_id)
    return {
        "open_refusal_count": len(opened),
        "open_campaign_ids": [item["campaign_id"] for item in opened[:20]],
    }


def _campaign(connection: sqlite3.Connection, org_id: str, campaign_id: str):
    row = connection.execute(
        "SELECT id, org_id, project_id, revision FROM campaigns WHERE id=? AND org_id=?",
        (campaign_id, org_id),
    ).fetchone()
    if row is None:
        raise NotFound("Campaign was not found.")
    return row


def _state(connection: sqlite3.Connection, org_id: str, campaign_id: str) -> dict[str, Any]:
    states = refusal_states(connection, org_id, campaign_id)
    if not states:
        raise NotFound("This campaign has no attempt-ledger refusal.")
    return states[0]


def _event(connection, live, campaign, event_type: str, payload: dict[str, Any]) -> None:
    Store._event(
        connection,
        {"id": live["id"], "org_id": live["org_id"]},
        campaign["project_id"],
        None,
        event_type,
        campaign["revision"],
        {"campaign_id": campaign["id"], **payload},
    )


def repair(connection: sqlite3.Connection, live: dict[str, Any], campaign_id: str):
    """Re-run the idempotent completion hook for a refused campaign. On success the refusal
    closes as repaired; a ledger refusal propagates (409) and the refusal stays open."""
    from .attempt_ledger import record_campaign_run_attempts

    campaign = _campaign(connection, live["org_id"], campaign_id)
    state = _state(connection, live["org_id"], campaign_id)
    if state["state"] == "repaired":
        raise Conflict(f"{REFUSAL_NOT_OPEN}: the refusal was already repaired")
    written = record_campaign_run_attempts(connection, campaign_id)
    _event(
        connection,
        live,
        campaign,
        REPAIRED_EVENT,
        {"entries_written": len(written), "entry_ids": [entry.id for entry in written]},
    )
    return _state(connection, live["org_id"], campaign_id)


def acknowledge(
    connection: sqlite3.Connection, live: dict[str, Any], campaign_id: str, note: str
) -> dict[str, Any]:
    """Mark an open refusal seen without repairing it; the uncounted attempt stays
    uncounted. Acknowledging an acknowledged refusal replays it unchanged."""
    campaign = _campaign(connection, live["org_id"], campaign_id)
    state = _state(connection, live["org_id"], campaign_id)
    if state["state"] == "acknowledged":
        return state
    if state["state"] != "open":
        raise Conflict(f"{REFUSAL_NOT_OPEN}: the refusal was already repaired")
    _event(connection, live, campaign, ACKNOWLEDGED_EVENT, {"note": note})
    return _state(connection, live["org_id"], campaign_id)
