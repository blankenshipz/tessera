"""True-up commands of evidence-based Salad settlement (default off).

A person records the provider's billed total for a closed period. Only then, and only in
``release`` mode with a recorded owner enablement and a clear mismatch latch, may the counted
amount of that period's eligible attempts be lowered: to the billed total plus a margin, never
below the evidence bounds, and only for finished campaigns. Every ledger write goes through
``campaign_settlement``; this module decides who may ask, whether the period is acceptable
(checks R1 to R4), which attempts form the release set and what each one counts afterwards.

Only a release needs R4 (release mode, the enablement, a clear latch). A period that can only
add (a billed total above everything known, or a higher total for an accepted period) is
accepted in every mode, also ``off``, without an enablement and while latched: refusing it
would leave a cap counting less than the bill.

With the settlement policy ``off`` the enablement, acknowledgement and status commands refuse
with ``settlement_policy_off`` before they open the database, and a period that would lower
anything refuses with the same code and writes nothing.

Any refusal raises with a closed code and writes nothing: the command runs in one write
transaction with its idempotency row, so a refusal leaves no period, release, event or latch.

Check R3 (the later cleanup read) is fail closed. It needs the attempt's
``campaign.salad_group_deleted`` event to carry ``read.state`` of ``stopped`` or ``gone``. An
attempt whose stored receipt has no such read is not released and stays at its hold.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Hashable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import Field, ValidationError

from . import salad_settlement_policy as settlement_policy
from . import salad_trueup_schema as trueup_schema
from .campaign_failure_origin import STOP_ORIGIN_EVENT, stop_origin_payload
from .campaign_models import TERMINAL_CAMPAIGN, _Strict
from .campaign_settlement import (
    TRUEUP_BASIS,
    ZERO_ONLY_BASES,
    apply_trueup_excess,
    campaign_reopenable,
    compute_charge_entries,
    release_to_trueup,
)
from .salad_evidence_bound import allocate_release, trueup_target_cents
from .store import Conflict, Forbidden, NotFound, Store, StoreError, _connect, _parse_utc, utc_now

TRUEUPS_PATH = "/salad/settlement/trueups"
ENABLEMENT_PATH = "/salad/settlement/release-enablement"
LATCH_ACK_PATH = "/salad/settlement/latch/ack"
STATUS_PATH = "/salad/settlement/status"

CLEANUP_EVENT = "campaign.salad_group_deleted"
RELEASE_ENABLED_EVENT = "salad_settlement.release_enabled"
LATCH_ACKNOWLEDGED_EVENT = "salad_settlement.latch_acknowledged"
LATE_OVERRUN_EVENT = "campaign.late_overrun"
BLOCKED_EVENT = "campaign.blocked"

# Closed refusal codes. The message of a refusal is ``"<code>: <text>"``.
REFUSALS = {
    settlement_policy.POLICY_OFF: "Evidence-based Salad settlement is off.",
    "mode_not_release": "The settlement policy mode is not release.",
    "release_not_enabled": "No owner enablement of true-up release is recorded.",
    "trueup_latched": "The true-up mismatch latch is set; a person must acknowledge it first.",
    "period_invalid": "The period needs two ISO-8601 times with an offset, start before end.",
    "period_too_young": "The period ended too recently for its billed total to be accepted.",
    "period_overlaps": "The period overlaps an accepted period of the same billing scope.",
    "correction_not_higher": "A corrected total for an accepted period must be higher.",
    "no_eligible_attempt": "No attempt of this period is eligible for a true-up release.",
    "no_attempt_to_carry_excess": "No settled Salad attempt of this period can carry the excess.",
    "not_latched": "No true-up mismatch latch of this organization is waiting.",
    "already_enabled": "True-up release is already enabled.",
}

_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Cents = Annotated[int, Field(strict=True, ge=0, le=10_000_000_000)]


class RecordTrueupPeriod(_Strict):
    billing_scope: Annotated[str, Field(min_length=1, max_length=200)]
    period_start: Annotated[str, Field(min_length=1, max_length=64)]
    period_end: Annotated[str, Field(min_length=1, max_length=64)]
    # The provider's usage for the period before credits or discounts, in whole cents.
    gross_usage_cents: _Cents
    source_reference: Annotated[str, Field(min_length=1, max_length=500)]
    evidence_digest: _Digest


class EnableRelease(_Strict):
    # The project whose event log records the enablement (events belong to a project).
    project_id: Annotated[str, Field(min_length=1, max_length=200)]
    reason: Annotated[str, Field(min_length=1, max_length=300)]


class AcknowledgeLatch(_Strict):
    project_id: Annotated[str, Field(min_length=1, max_length=200)]
    reason: Annotated[str, Field(min_length=1, max_length=300)]


class TrueupRefusal(Conflict):
    """A true-up command refused with a closed code; nothing was written."""

    def __init__(self, code: str) -> None:
        super().__init__(f"{code}: {REFUSALS[code]}")
        self.code = code


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _moment(value: Any) -> datetime | None:
    """A stored or submitted time as an aware datetime, or None when it cannot be read."""
    if type(value) is not str:
        return None
    try:
        return _parse_utc(value)
    except (ValueError, StoreError):
        return None


def split_by_hold(amount: int, holds: Sequence[tuple[str, int]]) -> dict[str, int]:
    """Split ``amount`` over attempts pro rata by hold: largest remainder, ties by attempt id.

    Exact integers only. The parts always sum to ``amount``."""
    members = sorted(holds)
    weights = {attempt_id: max(int(hold), 0) for attempt_id, hold in members}
    total = sum(weights.values())
    if not members or amount < 0:
        raise ValueError("an excess needs at least one attempt and a non-negative amount")
    if total == 0:
        weights = {attempt_id: 1 for attempt_id, _ in members}
        total = len(members)
    parts = {attempt_id: amount * weight // total for attempt_id, weight in weights.items()}
    left = amount - sum(parts.values())
    order = sorted(members, key=lambda m: (-(amount * weights[m[0]] % total), m[0]))
    for attempt_id, _ in order[:left]:
        parts[attempt_id] += 1
    return parts


def _cleanup_read_ok(connection: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """R3: a stored cleanup receipt whose later read says stopped or gone, and whose accrued
    figure, if present, is not above the recorded estimate. Anything unreadable is a no."""
    events = connection.execute(
        """SELECT payload_json FROM events WHERE event_type=? AND org_id=? AND project_id=?
        AND json_extract(payload_json, '$.attempt_id')=? ORDER BY cursor""",
        (CLEANUP_EVENT, row["org_id"], row["project_id"], row["attempt_id"]),
    ).fetchall()
    if not events:
        return False
    for event in events:
        try:
            payload = json.loads(event["payload_json"])
        except (TypeError, ValueError):
            return False
        read = payload.get("read") if isinstance(payload, dict) else None
        if not isinstance(read, dict) or read.get("state") not in ("stopped", "gone"):
            return False
        if "accrued_cents" in payload:
            try:
                accrued = Decimal(str(payload["accrued_cents"]))
                estimate = Decimal(str(row["estimate_cents"]))
            except (InvalidOperation, TypeError, ValueError):
                return False
            if isinstance(payload["accrued_cents"], (float, bool)):
                return False
            if not accrued.is_finite() or not estimate.is_finite() or accrued > estimate:
                return False
    return True


def _group_key(connection: sqlite3.Connection, row: sqlite3.Row) -> Hashable | None:
    """The cap group of an attempt: project, the delegations its campaign was approved under,
    and the month the campaign finished (the monthly cap reads ``updated_at``)."""
    finished = _moment(row["campaign_updated_at"])
    if finished is None:
        return None
    delegations = tuple(
        sorted(
            entry[0]
            for entry in connection.execute(
                """SELECT DISTINCT delegation_id FROM campaign_approvals
                WHERE campaign_id=? AND delegation_id IS NOT NULL""",
                (row["campaign_id"],),
            )
        )
    )
    return (row["project_id"], delegations, finished.strftime("%Y-%m"))


_CANDIDATES = f"""SELECT e.attempt_id, e.org_id, e.hold_cents AS evidence_hold, e.bound_cents,
    e.estimate_cents, e.stop_observed_at, a.campaign_id, a.hold_cents, a.settled_cents,
    a.settlement_basis, a.created_at, c.project_id, c.status AS campaign_status,
    c.updated_at AS campaign_updated_at, c.stop_reason AS campaign_stop_reason,
    sa.charged_cents, sa.settlement_confirmed_at, sa.attempt_id AS salad_attempt_id
    FROM {trueup_schema.EVIDENCE_TABLE} e
    JOIN campaign_stage_attempts a ON a.id = e.attempt_id
    JOIN campaigns c ON c.id = a.campaign_id AND c.org_id = e.org_id
    LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
    WHERE e.org_id=? AND e.billing_scope=? AND e.refusal_code IS NULL
    AND e.bound_cents IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM {trueup_schema.RELEASES_TABLE} r
        WHERE r.attempt_id = e.attempt_id)
    ORDER BY e.attempt_id"""

_KNOWN = f"""SELECT a.id AS attempt_id, a.campaign_id, a.hold_cents, a.settled_cents,
    a.settlement_basis, a.created_at, a.updated_at, c.status AS campaign_status,
    c.project_id, c.updated_at AS campaign_updated_at
    FROM campaign_salad_attempts sa
    JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
    JOIN campaigns c ON c.id = a.campaign_id
    LEFT JOIN {trueup_schema.EVIDENCE_TABLE} e ON e.attempt_id = a.id
    WHERE c.org_id=? AND (e.billing_scope IS NULL OR e.billing_scope=?)
    ORDER BY a.id"""


def select_release_set(
    connection: sqlite3.Connection,
    org_id: str,
    billing_scope: str,
    start: datetime,
    end: datetime,
    *,
    quiet_seconds: int,
) -> list[dict[str, Any]]:
    """The release set S of one period, each row with its cap group. Fail closed: an attempt
    is left out (and stays at its hold) unless every condition is proven from the records."""
    quiet_until = end - timedelta(seconds=quiet_seconds)
    selected: list[dict[str, Any]] = []
    for row in connection.execute(_CANDIDATES, (org_id, billing_scope)):
        hold = row["hold_cents"]
        reserved = _moment(row["created_at"])
        stopped = _moment(row["stop_observed_at"])
        if (
            reserved is None
            or stopped is None
            or reserved < start
            or stopped > quiet_until
            or stopped < reserved
            or row["campaign_status"] not in TERMINAL_CAMPAIGN
            or row["settlement_basis"] != TRUEUP_BASIS
            or hold < 1
            or row["settled_cents"] != hold
            or row["evidence_hold"] != hold
            or not 1 <= row["bound_cents"] <= hold
            or row["salad_attempt_id"] is None
            or row["charged_cents"] is not None
            or row["settlement_confirmed_at"] is not None
        ):
            continue
        if not _cleanup_read_ok(connection, row):
            continue
        # A recorded compute charge is a human charge even before the late-charge pass has
        # absorbed it; a campaign that was reopened, or still can be, is not finished for good.
        if compute_charge_entries(connection, row["attempt_id"]):
            continue
        if campaign_reopenable(connection, row["campaign_id"]):
            continue
        group = _group_key(connection, row)
        if group is None:
            continue
        selected.append(
            {
                "attempt_id": row["attempt_id"],
                "hold_cents": hold,
                "bound_cents": row["bound_cents"],
                "group": group,
            }
        )
    return selected


def known_attempts(
    connection: sqlite3.Connection,
    org_id: str,
    billing_scope: str,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """Every Salad attempt of the organization whose life overlaps the period, with what it
    counts today (its settled amount, else its hold) and its cap group.

    The set is wide on purpose, which makes the "billed above everything known" decision
    less likely, never more: an attempt with no evidence row is counted for every billing
    scope, and the overlap reads ``updated_at``, which later writes move forward. Only an
    attempt recorded under another billing scope, or whose times cannot be read, is left
    out. Either way no amount is lowered here; the result is at least today's count."""
    known = []
    for row in connection.execute(_KNOWN, (org_id, billing_scope)):
        created, updated = _moment(row["created_at"]), _moment(row["updated_at"])
        if created is None or updated is None or created > end or updated < start:
            continue
        settled = row["settled_cents"]
        known.append(
            {
                "attempt_id": row["attempt_id"],
                "campaign_id": row["campaign_id"],
                "hold_cents": row["hold_cents"],
                "counted_cents": row["hold_cents"] if settled is None else settled,
                # An unreadable finish time puts the attempt in a group of its own, which
                # then carries the whole total: more is counted, never less.
                "group": _group_key(connection, row) or ("alone", row["attempt_id"]),
                "carries_excess": settled is not None
                and row["settlement_basis"] not in ZERO_ONLY_BASES,
            }
        )
    return known


def excess_parts(known: Sequence[dict[str, Any]], amount_for) -> dict[str, int]:
    """What each attempt adds so that every cap group carries the whole total, as each group
    of a release does. ``amount_for(members)`` is what one group still has to add; it is split
    over the group's settled attempts pro rata by hold. A group with nothing settled cannot
    carry anything (its attempts are still held in full)."""
    groups: dict[Hashable, list[dict[str, Any]]] = {}
    for entry in known:
        groups.setdefault(entry["group"], []).append(entry)
    parts: dict[str, int] = {}
    for members in groups.values():
        carriers = [(e["attempt_id"], e["hold_cents"]) for e in members if e["carries_excess"]]
        amount = amount_for(members)
        if carriers and amount > 0:
            parts.update(split_by_hold(amount, carriers))
    return parts


# The constants an addition uses when no policy is configured: the documented defaults.
_OFF_POLICY = settlement_policy.SettlementPolicy.model_validate(
    {"schema": settlement_policy.SETTLEMENT_POLICY_SCHEMA, "mode": "off"}
)


class SaladTrueupStore(Store):
    """The four true-up commands. Tenant identity is the authenticated principal's."""

    @staticmethod
    def _mode_or_refuse() -> settlement_policy.SettlementPolicy:
        policy = settlement_policy.current()
        if policy is None or policy.mode == "off":
            raise TrueupRefusal(settlement_policy.POLICY_OFF)
        return policy

    def _release_gate(
        self,
        connection: sqlite3.Connection,
        actor: dict[str, Any],
        policy: settlement_policy.SettlementPolicy,
    ) -> None:
        """R4, for a period that would lower a counted amount: release mode, a recorded owner
        enablement, a clear latch. A period that only adds never comes here."""
        if policy.mode == "off":
            raise TrueupRefusal(settlement_policy.POLICY_OFF)
        if policy.mode != "release":
            raise TrueupRefusal("mode_not_release")
        state = trueup_schema.read_state(connection)
        if not self._enabled_for(connection, actor, state):
            raise TrueupRefusal("release_not_enabled")
        if trueup_schema.latched(state):
            raise TrueupRefusal("trueup_latched")

    @staticmethod
    def _require_human(connection: sqlite3.Connection, actor: dict[str, Any]) -> None:
        """Agents, workers and external-scope credentials never reach the true-up."""
        refused = Forbidden("A human must manage the Salad settlement true-up.")
        if actor.get("kind") in ("worker", "agent") or actor["role"] != "human":
            raise refused
        scoped = connection.execute(
            "SELECT 1 FROM external_agent_scopes WHERE credential_id=?",
            (actor.get("credential_id"),),
        ).fetchone()
        if scoped is not None:
            raise refused

    @staticmethod
    def _enabled_for(connection: sqlite3.Connection, actor: dict[str, Any], state: Any) -> bool:
        """An enablement counts only when a principal of the caller's organization recorded
        it (the state row is one singleton for the whole deployment)."""
        if not trueup_schema.release_enabled(state):
            return False
        return (
            connection.execute(
                "SELECT 1 FROM principals WHERE id=? AND org_id=?",
                (state["release_enabled_by"], actor["org_id"]),
            ).fetchone()
            is not None
        )

    def _emitter(self, actor: dict[str, Any]):
        def emit(
            connection: sqlite3.Connection,
            campaign_id: str,
            event_type: str,
            payload: dict[str, Any],
        ) -> None:
            campaign = connection.execute(
                "SELECT id, project_id, revision FROM campaigns WHERE id=? AND org_id=?",
                (campaign_id, actor["org_id"]),
            ).fetchone()
            if campaign is None:
                raise NotFound("Campaign was not found.")
            self._event(
                connection,
                {"id": actor["id"], "org_id": actor["org_id"]},
                campaign["project_id"],
                None,
                event_type,
                campaign["revision"],
                {"campaign_id": campaign_id, **payload},
            )

        return emit

    def _add_excess(
        self,
        connection: sqlite3.Connection,
        actor: dict[str, Any],
        parts: dict[str, int],
        now: str,
    ) -> list[dict[str, Any]]:
        """Add each part through the settlement module, then apply the late-overrun rule of
        a late human charge: a finished campaign now above its cap gets
        ``campaign.late_overrun``; a running one is blocked (``budget_overrun``) and the
        releases it no longer needs are freed."""
        emit = self._emitter(actor)
        added = []
        touched: dict[str, int] = {}
        for attempt_id in sorted(parts):
            if parts[attempt_id] <= 0:
                continue
            result = apply_trueup_excess(connection, attempt_id, parts[attempt_id], now, emit=emit)
            touched[result["campaign_id"]] = (
                touched.get(result["campaign_id"], 0) + result["delta_cents"]
            )
            added.append(
                {
                    "attempt_id": attempt_id,
                    "delta_cents": result["delta_cents"],
                    "settled_cents": result["settled_cents"],
                }
            )
        for campaign_id in sorted(touched):
            campaign = connection.execute(
                """SELECT status, held_cents, settled_cents, budget_cap_cents FROM campaigns
                WHERE id=? AND org_id=?""",
                (campaign_id, actor["org_id"]),
            ).fetchone()
            if (
                campaign is None
                or campaign["held_cents"] + campaign["settled_cents"]
                <= campaign["budget_cap_cents"]
            ):
                continue
            if campaign["status"] in TERMINAL_CAMPAIGN:
                emit(
                    connection,
                    campaign_id,
                    LATE_OVERRUN_EVENT,
                    {"delta_cents": touched[campaign_id]},
                )
                continue
            blocked = connection.execute(
                """UPDATE campaigns SET status='blocked', stop_reason=COALESCE(stop_reason,
                'budget_overrun'), updated_at=? WHERE id=? AND org_id=? AND status='running'""",
                (now, campaign_id, actor["org_id"]),
            ).rowcount
            if blocked:
                emit(connection, campaign_id, BLOCKED_EVENT, {"reason": "budget_overrun"})
                origin = stop_origin_payload(connection, campaign_id)
                if origin is not None:
                    emit(connection, campaign_id, STOP_ORIGIN_EVENT, origin)
                self._free_blocked(connection, campaign_id, now)
        return added

    @staticmethod
    def _free_blocked(connection: sqlite3.Connection, campaign_id: str, now: str) -> None:
        """What the runner does when it blocks a campaign: record the freed provider slots
        and revoke the releases nothing still needs, in the same transaction."""
        from .campaign_release_scope import free_idle_campaign_releases
        from .campaign_slot_reclaim import record_freed_slots
        from .campaign_store import CampaignStore

        def record(connection, campaign, event_type, payload, **extra):
            CampaignStore.record_runner_event(
                CampaignStore,  # type: ignore[arg-type]  # the writer needs no instance state
                connection,
                campaign,
                event_type,
                payload,
                **extra,
            )

        record_freed_slots(connection, campaign_id, trigger="campaign_blocked", record_event=record)
        free_idle_campaign_releases(
            connection, campaign_id, trigger="campaign_blocked", now=now, record_event=record
        )

    def record_period(
        self, principal: dict[str, Any], key: str, digest: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        # No refusal by mode here: a period that only adds is accepted in every mode.
        policy = settlement_policy.current() or _OFF_POLICY
        try:
            body = RecordTrueupPeriod.model_validate(payload)
        except ValidationError:
            raise StoreError("Invalid Salad true-up period request.") from None
        start, end = _moment(body.period_start), _moment(body.period_end)
        if start is None or end is None or start >= end:
            raise TrueupRefusal("period_invalid")
        period_start, period_end = _stamp(start), _stamp(end)
        billed = body.gross_usage_cents

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(connection, actor)
            # R1: the period closed long enough ago.
            now = utc_now()
            if end + timedelta(seconds=policy.min_period_age_seconds) > _parse_utc(now):
                raise TrueupRefusal("period_too_young")
            # R2: no overlap with an accepted period, except a higher total for the same one.
            earlier = []
            for row in connection.execute(
                f"""SELECT * FROM {trueup_schema.PERIODS_TABLE}
                WHERE org_id=? AND billing_scope=? ORDER BY created_at, period_id""",
                (actor["org_id"], body.billing_scope),
            ):
                other_start, other_end = _moment(row["period_start"]), _moment(row["period_end"])
                if other_start is None or other_end is None:
                    raise TrueupRefusal("period_overlaps")
                if other_start == start and other_end == end:
                    earlier.append(row)
                elif start < other_end and other_start < end:
                    raise TrueupRefusal("period_overlaps")
            period = {
                "period_id": "stp_" + uuid.uuid4().hex,
                "org_id": actor["org_id"],
                "billing_scope": body.billing_scope,
                "period_start": period_start,
                "period_end": period_end,
                "gross_usage_cents": billed,
                "request_digest": digest,
                "source_reference": body.source_reference,
                "evidence_digest": body.evidence_digest,
                "actor": actor["id"],
            }
            margin = policy.trueup_margin_percent
            if earlier:
                return 201, self._correct(connection, actor, period, earlier, margin, now)
            release_set = select_release_set(
                connection,
                actor["org_id"],
                body.billing_scope,
                start,
                end,
                quiet_seconds=policy.quiet_seconds,
            )
            target = trueup_target_cents(billed, len(release_set), margin_percent=margin)
            known = known_attempts(connection, actor["org_id"], body.billing_scope, start, end)
            counted = sum(entry["counted_cents"] for entry in known)
            # Billed above everything known: nothing is lowered and no R4 check applies. Every
            # cap group is raised until it alone counts the whole target.
            parts = (
                excess_parts(
                    known, lambda members: target - sum(e["counted_cents"] for e in members)
                )
                if target > counted
                else {}
            )
            if parts:
                period.update(target_cents=target, outcome="excess")
                trueup_schema.insert_period(connection, period, now)
                added = self._add_excess(connection, actor, parts, now)
                trueup_schema.set_latch(
                    connection, reason="billed_above_known", period_id=period["period_id"]
                )
                return 201, {
                    "period_id": period["period_id"],
                    "outcome": "excess",
                    "gross_usage_cents": billed,
                    "target_cents": target,
                    "known_counted_cents": counted,
                    "excess_cents": sum(entry["delta_cents"] for entry in added),
                    "freed_cents": 0,
                    "released": [],
                    "excess": added,
                    "latched": True,
                }
            # A bill above everything known that nothing settled can carry is refused for
            # that reason before the release gate: no gate setting could make it succeed.
            if target > counted:
                raise TrueupRefusal("no_attempt_to_carry_excess")
            # R4: only what follows can lower a counted amount.
            self._release_gate(connection, actor, policy)
            if not release_set:
                raise TrueupRefusal("no_eligible_attempt")
            allocations = allocate_release(release_set, billed, margin_percent=margin)
            bounds = sum(entry["bound_cents"] for entry in release_set)
            outcome = "released_mismatch" if billed > bounds else "released"
            period.update(target_cents=target, outcome=outcome)
            result = release_to_trueup(
                connection,
                period,
                [
                    {"attempt_id": a.attempt_id, "released_to_cents": a.released_to_cents}
                    for a in allocations
                ],
                now,
                emit=self._emitter(actor),
            )
            return 201, {
                "period_id": period["period_id"],
                "outcome": outcome,
                "gross_usage_cents": billed,
                "target_cents": target,
                "bound_cents": bounds,
                "hold_cents": result["hold_cents"],
                "counted_cents": result["counted_cents"],
                "freed_cents": result["freed_cents"],
                "released": [
                    {
                        "attempt_id": entry["attempt_id"],
                        "hold_cents": entry["hold_cents"],
                        "bound_cents": entry["bound_cents"],
                        "released_to_cents": entry["released_to_cents"],
                    }
                    for entry in result["released"]
                ],
                "excess": [],
                "latched": outcome == "released_mismatch",
            }

        return self._mutate(principal, key, "POST", TRUEUPS_PATH, digest, command)

    def _correct(
        self,
        connection: sqlite3.Connection,
        actor: dict[str, Any],
        period: dict[str, Any],
        earlier: list[Any],
        margin: int,
        now: str,
    ) -> dict[str, Any]:
        """A higher total for an accepted period: it can only add. Every cap group of the
        attempts that period released carries the whole difference (as each carried the
        whole billed total); with nothing released, every cap group of the period's settled
        attempts carries it. No R4 check: accepted in every mode and while latched."""
        billed = period["gross_usage_cents"]
        previous_billed = max(row["gross_usage_cents"] for row in earlier)
        if billed <= previous_billed:
            raise TrueupRefusal("correction_not_higher")
        marks = ",".join("?" for _ in earlier)
        released = connection.execute(
            f"""SELECT r.attempt_id, r.hold_cents, a.campaign_id, c.project_id,
            c.updated_at AS campaign_updated_at
            FROM {trueup_schema.RELEASES_TABLE} r
            JOIN campaign_stage_attempts a ON a.id = r.attempt_id
            JOIN campaigns c ON c.id = a.campaign_id AND c.org_id = ?
            WHERE r.period_id IN ({marks}) ORDER BY r.attempt_id""",
            (actor["org_id"], *(row["period_id"] for row in earlier)),
        ).fetchall()
        target = trueup_target_cents(billed, len(released), margin_percent=margin)
        previous_target = max(row["target_cents"] for row in earlier)
        delta = max(target - previous_target, billed - previous_billed)
        target = max(target, previous_target + delta)
        parts: dict[str, int] = {}
        if released:
            groups: dict[Hashable, list[tuple[str, int]]] = {}
            for row in released:
                # An unreadable finish time puts the attempt in a group of its own, which
                # then carries the whole difference: more is counted, never less.
                group = _group_key(connection, row) or ("alone", row["attempt_id"])
                groups.setdefault(group, []).append((row["attempt_id"], row["hold_cents"]))
            for members in groups.values():
                parts.update(split_by_hold(delta, members))
        else:
            start, end = _parse_utc(period["period_start"]), _parse_utc(period["period_end"])
            known = known_attempts(connection, actor["org_id"], period["billing_scope"], start, end)
            parts = excess_parts(known, lambda members: delta)
            if not parts:
                raise TrueupRefusal("no_attempt_to_carry_excess")
        period.update(target_cents=target, outcome="excess")
        trueup_schema.insert_period(connection, period, now)
        added = self._add_excess(connection, actor, parts, now)
        trueup_schema.set_latch(
            connection, reason="billed_total_corrected", period_id=period["period_id"]
        )
        return {
            "period_id": period["period_id"],
            "outcome": "excess",
            "gross_usage_cents": billed,
            "target_cents": target,
            "corrects_gross_usage_cents": previous_billed,
            "excess_cents": sum(entry["delta_cents"] for entry in added),
            "freed_cents": 0,
            "released": [],
            "excess": added,
            "latched": True,
        }

    def enable_release(
        self, principal: dict[str, Any], key: str, digest: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        policy = self._mode_or_refuse()
        try:
            body = EnableRelease.model_validate(payload)
        except ValidationError:
            raise StoreError("Invalid true-up release enablement request.") from None

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(connection, actor)
            self._project(connection, actor, body.project_id)
            if policy.mode != "release":
                raise TrueupRefusal("mode_not_release")
            state = trueup_schema.read_state(connection)
            if trueup_schema.release_enabled(state):
                raise TrueupRefusal("already_enabled")
            now = utc_now()
            connection.execute(
                f"""INSERT INTO {trueup_schema.STATE_TABLE} (singleton, release_enabled_by,
                release_enabled_at, revision) VALUES (1, ?, ?, 1)
                ON CONFLICT(singleton) DO UPDATE SET
                release_enabled_by=excluded.release_enabled_by,
                release_enabled_at=excluded.release_enabled_at, revision=revision+1""",
                (actor["id"], now),
            )
            revision = trueup_schema.read_state(connection)["revision"]
            self._event(
                connection,
                {"id": actor["id"], "org_id": actor["org_id"]},
                body.project_id,
                None,
                RELEASE_ENABLED_EVENT,
                revision,
                {"reason": body.reason, "enabled_at": now},
            )
            return 201, {"release_enabled": True, "enabled_by": actor["id"], "enabled_at": now}

        return self._mutate(principal, key, "POST", ENABLEMENT_PATH, digest, command)

    def acknowledge_latch(
        self, principal: dict[str, Any], key: str, digest: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        self._mode_or_refuse()
        try:
            body = AcknowledgeLatch.model_validate(payload)
        except ValidationError:
            raise StoreError("Invalid true-up latch acknowledgement request.") from None

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(connection, actor)
            self._project(connection, actor, body.project_id)
            state = trueup_schema.read_state(connection)
            # Tenant check: only the organization whose period set the latch may clear it.
            owned = (
                trueup_schema.latched(state)
                and connection.execute(
                    f"SELECT 1 FROM {trueup_schema.PERIODS_TABLE} WHERE period_id=? AND org_id=?",
                    (state["latched_period_id"], actor["org_id"]),
                ).fetchone()
                is not None
            )
            if not owned:
                raise TrueupRefusal("not_latched")
            now = utc_now()
            connection.execute(
                f"""UPDATE {trueup_schema.STATE_TABLE} SET acknowledged_by=?, acknowledged_at=?,
                revision=revision+1 WHERE singleton=1 AND acknowledged_at IS NULL""",
                (actor["id"], now),
            )
            self._event(
                connection,
                {"id": actor["id"], "org_id": actor["org_id"]},
                body.project_id,
                None,
                LATCH_ACKNOWLEDGED_EVENT,
                state["revision"] + 1,
                {
                    "reason": body.reason,
                    "latched_reason": state["latched_reason"],
                    "period_id": state["latched_period_id"],
                },
            )
            return 200, {
                "latched": False,
                "acknowledged_by": actor["id"],
                "acknowledged_at": now,
                "period_id": state["latched_period_id"],
            }

        return self._mutate(principal, key, "POST", LATCH_ACK_PATH, digest, command)

    def status(self, principal: dict[str, Any]) -> dict[str, Any]:
        """Mode, enablement, latch and the caller's organization's accepted periods."""
        policy = self._mode_or_refuse()
        connection = _connect(self.database_path)
        try:
            actor = self._live_principal(connection, principal)
            self._require_human(connection, actor)
            state = trueup_schema.read_state(connection)
            periods = connection.execute(
                f"""SELECT period_id, billing_scope, period_start, period_end,
                gross_usage_cents, target_cents, outcome, created_at
                FROM {trueup_schema.PERIODS_TABLE} WHERE org_id=?
                ORDER BY created_at DESC, period_id DESC LIMIT 50""",
                (actor["org_id"],),
            ).fetchall()
            latch_period = state["latched_period_id"] if state is not None else None
            own_latch = latch_period is not None and any(
                True
                for _ in connection.execute(
                    f"SELECT 1 FROM {trueup_schema.PERIODS_TABLE} WHERE period_id=? AND org_id=?",
                    (latch_period, actor["org_id"]),
                )
            )
            latched = trueup_schema.latched(state)
            # The oldest recorded estimate of this organization that no accepted period covers
            # and no release lowered: how long the counted figure has waited for a true-up.
            oldest = connection.execute(
                f"""SELECT MIN(e.stop_observed_at) FROM {trueup_schema.EVIDENCE_TABLE} e
                WHERE e.org_id=? AND e.bound_cents IS NOT NULL
                AND e.stop_observed_at IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM {trueup_schema.RELEASES_TABLE} r
                    WHERE r.attempt_id=e.attempt_id)
                AND NOT EXISTS (SELECT 1 FROM {trueup_schema.PERIODS_TABLE} p
                    WHERE p.org_id=e.org_id AND p.billing_scope=e.billing_scope
                    AND p.period_start<=e.stop_observed_at AND e.stop_observed_at<p.period_end)""",
                (actor["org_id"],),
            ).fetchone()[0]
            return {
                "mode": policy.mode,
                "release_enabled": self._enabled_for(connection, actor, state),
                "latched": latched,
                # The reason and period are shown only to the organization that owns them.
                "latched_reason": state["latched_reason"] if latched and own_latch else None,
                "latched_period_id": latch_period if latched and own_latch else None,
                "min_period_age_seconds": policy.min_period_age_seconds,
                "quiet_seconds": policy.quiet_seconds,
                "trueup_margin_percent": policy.trueup_margin_percent,
                "periods": [dict(row) for row in periods],
                "oldest_untrued_stop_at": oldest,
            }
        finally:
            connection.close()
