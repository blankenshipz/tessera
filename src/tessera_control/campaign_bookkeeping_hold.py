"""A verified run whose later bookkeeping step is refused is held, never failed (ADR 0237).

Once an attempt is verified (its provider's observation is ``succeeded``: an ``exited`` worker
run that passed, or a Salad run with ``salad_verdict='ok'``), the steps that only record what
already happened (disposition and custody release, resolution, artifact links, the grant's
reconcile and the lineage nodes and edges) must not turn the paid, valid run into
``failed_permanent``. A refusal of one of them (``Conflict``, a ``Forbidden`` that is not a
lapsed delegation, or a ``StoreError``) holds the attempt instead:

* the attempt keeps its status (``exited`` to ``reconciled``), so the stage stays ``running``,
  its outputs stay where they are, and its hold and settlement are untouched (the hold frees or
  settles nothing by itself);
* a ``Conflict`` is rebuilt from fresh state (a fresh ``expected_revision``) and replayed once
  at once, in a fresh intent slot; the refused intent committed nothing (an intent completes in
  the transaction of its effect) and is marked ``abandoned``;
* the held intent stays ``pending`` with ``held:<tries>:<class>`` in its ``error_class`` (no
  schema change) and is replayed with backoff, rebuilt whenever the fresh request differs, for
  :data:`HELD_REPLAY_LIMIT` tries;
* past the bound the runner stops replaying it, records one
  ``campaign.bookkeeping_needs_operator`` event naming ``needs operator: bookkeeping <step>
  refused <class>``, and the stuck detector reports it;
* the exits are the owner's replay request (``POST /campaigns/{id}/replay-bookkeeping``, one
  more try per request) or the existing reduce-only stage or campaign cancel, which unwinds the
  grant through its provider and leaves the retained artifacts in custody.

Before verification nothing changes: a refused step fails the attempt as it always did.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .campaign_models import TERMINAL_CAMPAIGN
from .experiments import (
    RETAINED_OUTPUT_INELIGIBLE,
    RETAINED_OUTPUT_LATE,
    RETAINED_OUTPUT_NOT_LINKED,
    RETAINED_VALUE_MISSING,
)
from .project_artifact_retention import (
    EVIDENCE_ARTIFACT_NOT_IN_PROJECT,
    PROJECT_ARTIFACT_RESERVED,
)
from .store import Conflict, Forbidden, StoreError

# The steps after verification that only record what already happened.
POST_VERIFICATION_STEPS = frozenset(
    {
        "record_disposition",
        "custody_release",
        "resolve_attempt",
        "link_artifacts",
        "derive_measurement",
        "reconcile_grant",
        "register_lineage_node",
        "record_lineage_edge",
    }
)
# Reduce-only steps bound to a revision that others move while the step waits (the executor's
# effects and observes; a grant's own writers). A stale request is rebuilt at the current
# revision in the next slot, never recorded as a permanent failure: a sticky one would leave the
# route's ``desired`` at ``run`` and the container billing until its deadline.
REVISION_REBUILD_STEPS = frozenset({"cancel_route", "revoke_grant"})
# Consecutive Conflicts of such a step before it fails as any refused step does.
STALE_REBUILD_LIMIT = 20
STALE_PREFIX = "stale:"
# Automatic held replays (the first refusal included) before the owner is asked.
HELD_REPLAY_LIMIT = 5
HELD_BACKOFF_SECONDS = 30.0
MAX_HELD_BACKOFF_SECONDS = 600.0
# A rebuilt request takes the next slot of this stride: ``ordinal % 1000`` (the slot) is kept.
REBUILD_STRIDE = 1_000_000
HELD_PREFIX = "held:"
# The derive step uses Conflict both for a refusal a retry can clear (a stale revision, a
# placement not committed yet, a custody integrity failure, degraded retention, a different
# backend) and for one it never can: a missing pointer value (ADR 0253), or an output that is
# otherwise not eligible evidence or not this attempt's (ADR 0259). Only the former is a
# bookkeeping hold; the latter is recorded as a not-recorded measurement with a closed code, so a
# finished run measures and settles.
#
# A late output is always held, never recorded as not recorded (ADR 0259 as amended by ADR
# 0260): a late required metric of a paid run could only be settled ``metrics_incomplete``, and
# that is never decided by a replay or an automatic retry. The derive first applies the
# completion-output rule itself (ADR 0260), so a verified run's own outputs, late only because its
# own completion stop fenced the grant, are measured. Any other late output stays held at the
# replay bound and shows as ``bookkeeping_needs_operator`` in stage status until the owner's
# re-judge (or an explicit operator decision) settles it.
DERIVE_VALUE_MISSING = RETAINED_VALUE_MISSING
# Message fragment -> closed code of a derive refusal that a replay cannot change.
DERIVE_NOT_RECORDED: dict[str, str] = {
    RETAINED_VALUE_MISSING: "value_missing",
    RETAINED_OUTPUT_INELIGIBLE: "output_ineligible",
    RETAINED_OUTPUT_NOT_LINKED: "output_not_linked",
    EVIDENCE_ARTIFACT_NOT_IN_PROJECT: "output_not_in_project",
    PROJECT_ARTIFACT_RESERVED: "output_reserved_for_deletion",
}


def derive_refusal_code(message: str | None) -> str | None:
    """The closed code of a derive refusal a replay cannot change, or None (ADR 0259)."""
    text = message or ""
    if RETAINED_OUTPUT_LATE in text:
        return None  # a late output is always held (ADR 0260), never recorded as not recorded
    for fragment, code in DERIVE_NOT_RECORDED.items():
        if fragment in text:
            return code
    return None


def is_holdable_refusal(step: str, error: BaseException) -> bool:
    """True when ADR 0237/0253/0259 should hold this refusal instead of failing the step."""
    if not isinstance(error, (Conflict, Forbidden, StoreError)):
        return False
    if step == "derive_measurement" and isinstance(error, Conflict):
        return derive_refusal_code(str(error)) is None
    return True


HELD_EVENT = "campaign.bookkeeping_held"
NEEDS_OPERATOR_EVENT = "campaign.bookkeeping_needs_operator"
REPLAY_REQUEST_EVENT = "campaign.bookkeeping_replay_requested"
SUGGESTED_ACTION = "replay_bookkeeping_step_or_cancel_stage"


def held_marker(count: int, error_class: str) -> str:
    return f"{HELD_PREFIX}{count}:{error_class[:80]}"


def held_count(error_class: str | None) -> int:
    """The persisted held replay count of a pending intent (0 when it was never held)."""
    if not error_class or not error_class.startswith(HELD_PREFIX):
        return 0
    try:
        return max(0, int(error_class[len(HELD_PREFIX) :].split(":", 1)[0]))
    except ValueError:
        return 0


def stale_marker(count: int) -> str:
    return f"{STALE_PREFIX}{count}"


def stale_count(error_class: str | None) -> int:
    """The Conflicts in a row a ``REVISION_REBUILD_STEPS`` slot has been rebuilt after."""
    if not error_class or not error_class.startswith(STALE_PREFIX):
        return 0
    count = error_class[len(STALE_PREFIX) :]
    return int(count) if count.isdecimal() else 0


def held_class(error_class: str | None) -> str | None:
    if not error_class or not error_class.startswith(HELD_PREFIX):
        return None
    parts = error_class[len(HELD_PREFIX) :].split(":", 1)
    return parts[1] if len(parts) == 2 else None


def held_backoff_seconds(count: int) -> float:
    """The wait before the next automatic replay after ``count`` refusals."""
    if count < 1:
        return 0.0
    return min(HELD_BACKOFF_SECONDS * 2.0 ** (count - 1), MAX_HELD_BACKOFF_SECONDS)


def needs_operator(step: str, error_class: str) -> str:
    return f"needs operator: bookkeeping {step} refused {error_class}"


def slot_of(ordinal: int) -> int:
    from .campaign_steps import GENERATION_WIDTH

    return ordinal % GENERATION_WIDTH


def replay_requested(
    connection: sqlite3.Connection,
    campaign: Mapping[str, Any],
    stage_key: str | None,
    attempt: int | None,
    step: str,
    slot: int,
    count: int,
) -> bool:
    """The owner asked for one more replay of this held slot at this held count."""
    row = connection.execute(
        """SELECT 1 FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.stage_key') IS ?
        AND json_extract(payload_json,'$.attempt') IS ?
        AND json_extract(payload_json,'$.step')=?
        AND json_extract(payload_json,'$.slot')=?
        AND json_extract(payload_json,'$.held_tries')=? LIMIT 1""",
        (
            campaign["project_id"],
            REPLAY_REQUEST_EVENT,
            campaign["id"],
            stage_key,
            attempt,
            step,
            slot,
            count,
        ),
    ).fetchone()
    return row is not None


def held_intents(connection: sqlite3.Connection, campaign_id: str) -> list[dict[str, Any]]:
    """Each pending held intent of the campaign with its attempt (a pure read)."""
    rows = connection.execute(
        """SELECT i.id AS intent_id, i.stage_key, i.attempt, i.step, i.ordinal, i.error_class,
        i.created_at, a.id AS attempt_id, a.status AS attempt_status, a.updated_at
        FROM campaign_step_intents i
        JOIN campaign_stage_attempts a ON a.campaign_id=i.campaign_id
            AND a.stage_key=i.stage_key AND a.attempt=i.attempt
        WHERE i.campaign_id=? AND i.status='pending' AND i.error_class LIKE 'held:%'
        ORDER BY i.stage_key, i.attempt, i.step, i.ordinal""",
        (campaign_id,),
    ).fetchall()
    out = []
    for row in rows:
        entry = dict(row)
        entry["held_tries"] = held_count(row["error_class"])
        entry["held_class"] = held_class(row["error_class"]) or "refused"
        entry["slot"] = slot_of(int(row["ordinal"]))
        entry["needs_operator"] = entry["held_tries"] >= HELD_REPLAY_LIMIT
        out.append(entry)
    return out


class ReplayBookkeeping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stage_key: str = Field(min_length=1, max_length=64)
    attempt: int = Field(ge=1, le=5)
    reason: str = Field(min_length=1, max_length=300)


class BookkeepingReplay:
    """``CampaignStore`` mixin: the owner's replay of a held bookkeeping step (ADR 0237)."""

    def _bookkeeping_actor(self, connection: sqlite3.Connection, live: dict[str, Any]) -> None:
        """The owner's own credential, like a campaign cancel; never an agent or worker."""
        if (
            live.get("kind") == "worker"
            or self._external_scope(connection, live)
            or live["role"] != "human"
        ):
            raise Forbidden("A bookkeeping replay needs the owner's control credential.")

    def replay_bookkeeping(
        self, principal, campaign_id: str, key: str, digest: str, payload
    ) -> tuple[int, dict[str, Any]]:
        """Ask the runner for one more try of each held step of one attempt past its bound.

        Writes one audited ``campaign.bookkeeping_replay_requested`` event per held slot, bound
        to its held count; it grants nothing new (the step is the one the approval already
        delegated), settles nothing and frees nothing. Refused (409, nothing written) for a
        finished campaign and for an attempt with no held step past the automatic bound."""
        try:
            body = ReplayBookkeeping.model_validate(payload)
        except ValidationError as error:
            raise StoreError("Invalid bookkeeping replay request.") from error

        def command(connection: sqlite3.Connection, live: dict[str, Any]):
            self._bookkeeping_actor(connection, live)
            campaign = dict(self._readable_campaign(connection, live, campaign_id))
            if campaign["status"] in TERMINAL_CAMPAIGN:
                raise Conflict("A finished campaign has no held bookkeeping step to replay.")
            held = [
                entry
                for entry in held_intents(connection, campaign["id"])
                if entry["stage_key"] == body.stage_key and entry["attempt"] == body.attempt
            ]
            due = [entry for entry in held if entry["needs_operator"]]
            if not due:
                raise Conflict(
                    "No bookkeeping step of this attempt is held past its automatic replays"
                    + (": the runner is still replaying it" if held else ".")
                )
            requested = []
            for entry in due:
                if replay_requested(
                    connection,
                    campaign,
                    entry["stage_key"],
                    entry["attempt"],
                    entry["step"],
                    entry["slot"],
                    entry["held_tries"],
                ):
                    continue  # already asked at this count; the runner has not replayed yet
                self._event(
                    connection,
                    live,
                    campaign["project_id"],
                    None,
                    REPLAY_REQUEST_EVENT,
                    1,
                    {
                        "campaign_id": campaign["id"],
                        "attempt_id": entry["attempt_id"],
                        "stage_key": entry["stage_key"],
                        "attempt": entry["attempt"],
                        "step": entry["step"],
                        "slot": entry["slot"],
                        "held_tries": entry["held_tries"],
                        "held_class": entry["held_class"],
                        "reason": body.reason,
                        "requested_by_principal_id": live["id"],
                    },
                )
                requested.append({"step": entry["step"], "slot": entry["slot"]})
            return 200, {
                "campaign_id": campaign["id"],
                "stage_key": body.stage_key,
                "attempt": body.attempt,
                "requested": requested,
                "held": [
                    {
                        "step": e["step"],
                        "slot": e["slot"],
                        "held_tries": e["held_tries"],
                        "held_class": e["held_class"],
                        "needs_operator": e["needs_operator"],
                    }
                    for e in held
                ],
            }

        return self._mutate(
            principal,
            key,
            "POST",
            f"/campaigns/{campaign_id}/replay-bookkeeping",
            digest,
            command,
        )


def finding_evidence(entry: Mapping[str, Any], age_seconds: int) -> dict[str, Any]:
    """The stuck detector's evidence for a held slot past its bound (ids, codes, counts)."""
    return {
        "attempt_id": entry["attempt_id"],
        "attempt": entry["attempt"],
        "attempt_status": entry["attempt_status"],
        "bookkeeping_held": True,
        "step": entry["step"],
        "held_class": entry["held_class"],
        "held_tries": entry["held_tries"],
        "needs_operator": needs_operator(entry["step"], entry["held_class"]),
        "age_seconds": age_seconds,
    }
