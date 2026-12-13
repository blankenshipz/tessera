"""Layered concurrency limits of one campaign (ADR 0254, amending ADR 0061 and ADR 0208).

How many of a campaign's stages run at once is bounded by several layers, each set by a
different party:

* ``campaign``: the campaign's own ``max_concurrent_stages`` (ADR 0061), set by the submitting
  agent or a person through ``POST /campaigns/{id}/concurrency-limit``; raised or lowered.
* ``project``: the project's ``max_concurrency`` (ADR 0171), set by a person.
* ``operator_project_ceiling``: ``TESSERA_MAX_PROJECT_CONCURRENCY``, the operator's environment.
* ``control_route_width``: control's ``salad_max_concurrent_routes`` (operator file).
* ``executor_route_limit``: the executors' reported ``max_concurrent_paid_routes`` (summed).
* ``guardian_frame_limit``: the guardians' ``max_open_billable_frames`` (summed), as reported.

Everything here reads; nothing writes. ``raise_ceiling`` is evaluated inside the steering
command's own transaction; ``effective_limits`` runs on a plain read connection and never
takes a write lock.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .campaign_models import normalize, parse_spec_json
from .concurrency_ceiling import operator_concurrency_ceiling

SALAD = "salad"
LIMIT_EVENT = "campaign.concurrency_limited"

LAYER_CAMPAIGN = "campaign"
LAYER_PROJECT = "project"
LAYER_OPERATOR = "operator_project_ceiling"
LAYER_CONTROL_WIDTH = "control_route_width"
LAYER_EXECUTOR = "executor_route_limit"
LAYER_GUARDIAN = "guardian_frame_limit"

ACTOR_KINDS = frozenset({"human", "agent"})


def _stages(campaign: Any) -> tuple[Any, ...]:
    try:
        return normalize(parse_spec_json(campaign["spec_json"])).stages
    except Exception:  # noqa: BLE001 - an unreadable spec only means "no Salad facts"
        return ()


def salad_use(campaign: Any) -> tuple[bool, bool]:
    """(any stage may run on Salad, every stage can run only on Salad)."""
    stages = _stages(campaign)
    if not stages:
        return False, False
    may = [SALAD in stage.candidate_ids for stage in stages]
    only = [set(stage.candidate_ids) == {SALAD} for stage in stages]
    return any(may), all(only)


def salad_route_width() -> int | None:
    """Control's ``salad_max_concurrent_routes`` (None: unset or no Salad provider)."""
    from .campaign_providers import get_provider

    try:
        provider = get_provider(SALAD)
    except KeyError:
        return None
    width = getattr(provider, "route_width", None)
    return width if type(width) is int else None


def project_limit(connection: sqlite3.Connection, project_id: str) -> int | None:
    """The project's stored ``max_concurrency`` (None: limits not configured)."""
    row = connection.execute(
        "SELECT max_concurrency FROM execution_project_limits WHERE project_id=?", (project_id,)
    ).fetchone()
    return None if row is None else int(row["max_concurrency"])


def raise_ceiling(
    connection: sqlite3.Connection, campaign: Any
) -> tuple[int, str, list[dict[str, Any]]]:
    """The highest value a campaign limit may be raised to, the layer that sets it, and every
    layer considered. The operator's project ceiling always applies; the project's own limit
    when configured; control's Salad route width when every stage can only run on Salad (a
    wider limit could never be used then). Each layer carries its own configured value, so the
    named layer is the one to change; on a tie the more specific layer is named."""
    ceiling = operator_concurrency_ceiling().value
    layers: list[dict[str, Any]] = []
    stored = project_limit(connection, campaign["project_id"])
    if stored is not None:
        layers.append({"layer": LAYER_PROJECT, "value": stored})
    _, salad_only = salad_use(campaign)
    width = salad_route_width()
    if salad_only and width is not None:
        layers.append({"layer": LAYER_CONTROL_WIDTH, "value": width})
    layers.append({"layer": LAYER_OPERATOR, "value": ceiling})
    binding = min(layers, key=lambda item: item["value"])
    return binding["value"], binding["layer"], layers


def limit_setter_kind(connection: sqlite3.Connection, campaign: Any) -> str | None:
    """Who set the campaign's current limit: ``human``, ``agent``, or None when no limit event
    is found. The latest ``campaign.concurrency_limited`` event decides (``actor_kind`` in its
    payload, else the recording principal's role). Uses the (event_type, cursor) index."""
    row = connection.execute(
        """SELECT e.payload_json, p.role FROM events e
        LEFT JOIN principals p ON p.id = e.actor_principal_id
        WHERE e.event_type=? AND e.project_id=?
        AND json_extract(e.payload_json,'$.campaign_id')=?
        ORDER BY e.cursor DESC LIMIT 1""",
        (LIMIT_EVENT, campaign["project_id"], campaign["id"]),
    ).fetchone()
    if row is None:
        return None
    try:
        kind = json.loads(row["payload_json"]).get("actor_kind")
    except (TypeError, ValueError, AttributeError):
        kind = None
    if kind not in ACTOR_KINDS:
        kind = row["role"] if row["role"] in ACTOR_KINDS else None
    return kind


def person_limit_cap(connection: sqlite3.Connection, campaign: Any) -> tuple[bool, int | None]:
    """The most recent limit a person set on the campaign, which an agent may never raise above
    (ADR 0254 section 3). Returns ``(known, cap)``: ``cap`` is the ``to`` of the latest
    ``campaign.concurrency_limited`` event a person recorded, or None when no person ever set
    one. ``known`` is False when any limit event's setter cannot be resolved, or the latest
    person-set value is not a positive integer; the caller then fails closed."""
    rows = connection.execute(
        """SELECT e.payload_json, p.role FROM events e
        LEFT JOIN principals p ON p.id = e.actor_principal_id
        WHERE e.event_type=? AND e.project_id=?
        AND json_extract(e.payload_json,'$.campaign_id')=?
        ORDER BY e.cursor DESC""",
        (LIMIT_EVENT, campaign["project_id"], campaign["id"]),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return False, None
        if not isinstance(payload, dict):
            return False, None
        kind = payload.get("actor_kind")
        if kind not in ACTOR_KINDS:
            kind = row["role"] if row["role"] in ACTOR_KINDS else None
        if kind is None:
            return False, None
        if kind == "human":
            value = payload.get("to")
            if type(value) is not int or value < 1:
                return False, None
            return True, value
    return True, None


def _campaign_busy(connection: sqlite3.Connection, campaign_id: str) -> int:
    """Stages with an unfinished (or unknown) attempt: the runner's own ADR 0061 count."""
    from .campaign_runner import ACTIVE_ATTEMPT

    marks = ",".join("?" for _ in ACTIVE_ATTEMPT)
    row = connection.execute(
        f"""SELECT count(DISTINCT stage_key) AS n FROM campaign_stage_attempts
        WHERE campaign_id=? AND status IN ({marks}, 'unknown')""",
        (campaign_id, *sorted(ACTIVE_ATTEMPT)),
    ).fetchone()
    return int(row["n"]) if row else 0


def _project_unresolved(connection: sqlite3.Connection, project_id: str) -> int:
    row = connection.execute(
        """SELECT count(*) AS n FROM execution_grants WHERE project_id=?
        AND status IN ('active','cancel_requested')""",
        (project_id,),
    ).fetchone()
    return int(row["n"]) if row else 0


def limits_view(connection: sqlite3.Connection, campaign: Any, *, now: Any) -> dict[str, Any]:
    """Every layer's value and use, the binding layer and the effective limit (read-only)."""
    from .campaign_steering import MAX_CONCURRENT_LIMIT

    steering = connection.execute(
        "SELECT max_concurrent_stages FROM campaign_steering WHERE campaign_id=?",
        (campaign["id"],),
    ).fetchone()
    own = None if steering is None else steering["max_concurrent_stages"]
    busy = _campaign_busy(connection, campaign["id"])
    ceiling = operator_concurrency_ceiling().value
    stored = project_limit(connection, campaign["project_id"])
    unresolved = _project_unresolved(connection, campaign["project_id"])
    layers: list[dict[str, Any]] = [
        {
            "layer": LAYER_CAMPAIGN,
            "value": own,
            "set_by": limit_setter_kind(connection, campaign) if own is not None else None,
            "in_use": busy,
            "counts": "campaign stages with an unfinished attempt",
        },
        {
            "layer": LAYER_PROJECT,
            "value": None if stored is None else min(stored, ceiling),
            "configured": stored,
            "in_use": unresolved,
            "counts": "the project's unresolved execution grants (every campaign)",
        },
        {
            "layer": LAYER_OPERATOR,
            "value": ceiling,
            "in_use": unresolved,
            "counts": "the project's unresolved execution grants (every campaign)",
        },
    ]
    may_salad, salad_only = salad_use(campaign)
    salad: dict[str, Any] | None = None
    if may_salad:
        salad = _salad_layers(
            connection, campaign["project_id"], now=now, campaign_id=campaign["id"]
        )
        for layer in salad.pop("layers"):
            # The route layers bound this campaign's stages only when every stage is Salad-only;
            # otherwise they bound its Salad stages and are shown, not combined.
            layer["binds_campaign"] = salad_only
            layers.append(layer)
    binding_candidates = [
        layer
        for layer in layers
        if layer["value"] is not None and layer.get("binds_campaign", True)
    ]
    binding = (
        min(binding_candidates, key=lambda item: item["value"]) if binding_candidates else None
    )
    raise_to, raise_layer, _ = raise_ceiling(connection, campaign)
    return {
        "campaign_id": campaign["id"],
        "project_id": campaign["project_id"],
        "status": campaign["status"],
        "layers": layers,
        "effective_limit": None if binding is None else binding["value"],
        "binding_layer": None if binding is None else binding["layer"],
        "in_flight": {
            "campaign_stages": busy,
            "project_grants": unresolved,
            **({} if salad is None else {"salad": salad["in_flight"]}),
        },
        "campaign_limit_bounds": {
            "minimum": 1,
            "maximum": min(raise_to, MAX_CONCURRENT_LIMIT),
            "maximum_set_by": raise_layer,
        },
        "boundary": (
            "Read-only. The campaign limit may be raised or lowered with "
            "POST /campaigns/{id}/concurrency-limit; a limit a person set is raised only by a "
            "person. The other layers are set by a person (project) or the operator."
        ),
    }


def _salad_layers(
    connection: sqlite3.Connection, project_id: str, *, now: Any, campaign_id: str | None = None
) -> dict[str, Any]:
    """The Salad route layers from the one slot ledger (ADR 0241), as counts only."""
    from .campaign_providers import get_provider
    from .campaign_salad_slots import _REASON_WORDS, describe_holders, ledger

    try:
        provider = get_provider(SALAD)
    except KeyError:
        return {"layers": [], "in_flight": {"provider_registered": False}}
    entry = ledger(connection, provider, now=now, project_id=project_id)
    limits = entry["limits"]
    executor = limits.get("executor") or {}
    guardian = limits.get("guardian") or {}
    held = len(entry["held"])
    layers = [
        {
            "layer": LAYER_CONTROL_WIDTH,
            "value": limits.get("control_width"),
            "in_use": held,
            "counts": "Salad route slots held, every project",
        },
        {
            "layer": LAYER_EXECUTOR,
            "value": executor.get("max"),
            "in_use": executor.get("in_flight"),
            "counts": "routes in flight on the executors (their latest report)",
        },
        {
            "layer": LAYER_GUARDIAN,
            "value": guardian.get("max_open_frames"),
            "in_use": guardian.get("open_frames"),
            "counts": "open billable frames on the guardians (as last sampled)",
        },
    ]
    # ADR 0294: each held slot of this project in plain words. Holders of this campaign keep
    # their ids; other campaigns of the project (which the reader may not be scoped to read)
    # show only reason, age and words (GET /projects/{id}/salad-slots names them to readers);
    # other projects' holders are counted only (the width is shared provider-wide).
    mine = {
        row[0]
        for row in connection.execute("SELECT id FROM campaigns WHERE project_id=?", (project_id,))
    }
    visible = []
    for holder in describe_holders(
        connection, [h for h in entry["held"] if h.get("campaign_id") in mine], now=now
    ):
        if holder.get("campaign_id") != campaign_id:
            holder = {
                "reason": holder["reason"],
                "campaign_status": holder.get("campaign_status"),
                "held_since": holder.get("held_since"),
                "age_seconds": holder.get("age_seconds"),
                "explanation": "slot held by another campaign of this project: "
                + _REASON_WORDS.get(holder["reason"], holder["reason"])
                + "; GET /projects/{project_id}/salad-slots names it",
            }
        visible.append(holder)
    return {
        "layers": layers,
        "in_flight": {
            "provider_registered": True,
            "held_slots": held,
            "held_slot_holders": visible,
            "held_slots_other_projects": held - len(visible),
            "free_slots": entry["free_slots"],
            "binding_limit": entry["binding_limit"],
            "defer_reason": entry["defer_reason"],
        },
    }
