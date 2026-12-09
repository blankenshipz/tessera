"""Capacity-aware placement of campaign stages on approved provider candidates (ADR 0060).

A stage names its own provider and, optionally, ``alternate_providers`` in order. When the
stage is ready for a new attempt the runner asks ``decide`` which candidate to use. Placement
never adds a destination: it only chooses among the candidates the approved spec names, after
an agent's steering (pin or exclude, a filter over that list), and every check it makes is an
existing one (the provider registry, the runtime image floor of a pinned-fetch stage,
``check_stage`` enrollment,
``CampaignStore.check_stage_inputs`` trust, the campaign budget cap, the program budget, the
project limits, open provider exposure and the provider's own slot count). The first candidate
that passes all of them is chosen; when none does the stage waits, or fails exactly as a
single-provider stage would when no candidate can ever pass. The decision, with the reason each
other candidate was skipped, is recorded as a ``campaign.stage_placed`` event and copied into
the receipt.

ADR 0148: when the operator turns on allocation instability, a candidate whose GPU class lost
its allocation shortly after start too often moves behind eligible candidates for the next attempt
(``campaign_allocation_instability``), recorded on the placement.

A stage with no alternates is routed through ``decide`` only when an ADR 0058 reroute can apply
(``reroute_due``: its last attempt was an infrastructure failure, or ran on a reroute target).
Otherwise it keeps its single-provider behaviour, events and receipts unchanged, except that a
stage with a pinned-fetch manifest is refused there too when its one provider's executor image is
below the runtime floor (``runtime_floor_skip``).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import (
    campaign_allocation_instability,
    campaign_class_fallback,
    campaign_heavy_guard,
    campaign_image_pull,
    campaign_placement_preference,
    campaign_slot_reclaim,
    program_budget,
)
from .campaign_infra_retry import is_infra_class
from .campaign_models import (
    SALAD_PROVIDER,
    NormalStage,
    _validate_provider,
    stage_on_candidate,
    stage_provider,
)
from .campaign_providers import CHECKPOINT_INTERVAL, PINNED_FETCH_MANIFEST, runtime_capabilities_of
from .concurrency_ceiling import operator_concurrency_ceiling
from .store import Conflict

PLACED_EVENT = "campaign.stage_placed"
WAITING_EVENT = "campaign.stage_waiting_placement"
STEERED_EVENT = "campaign.placement_steered"
# A candidate whose executor image is below the runtime floor the stage needs (closed reason).
RUNTIME_FLOOR_REASON = "runtime_image_below_floor"

# Reasons a candidate is skipped. A transient reason can clear without a person (a slot frees,
# a hold settles); a permanent one cannot during this attempt.
TRANSIENT_REASONS = frozenset(
    {
        "no_free_slot",
        "project_limits",
        "exposure_open",
        "program_budget",
        "budget_in_flight",
        # The provider's credential is expired, revoked or pinned at another version: it clears
        # when an operator rotates it, so the stage waits or uses another candidate.
        "credential_unavailable",
        # ADR 0107: a heavy stage's local candidate refused by the operator; clears when a
        # remote candidate qualifies.
        campaign_heavy_guard.REFUSED_REASON,
    }
)
PERMANENT_REASONS = frozenset(
    {
        "excluded_by_steering",
        "not_pinned",
        "unregistered",
        "provider_invalid",
        "not_enrolled",
        "untrusted",
        # A provider's licence-label restriction refuses the stage's inputs (ADR 0113).
        "license_label",
        "over_run_cap",
        "over_campaign_budget",
        "plan_mismatch",
        "resource_limit_last_attempt",
        # ADR 0058 limits on a candidate listed only in ``retry.reroute_providers``.
        "infra_retry_only",
        "reroute_refused",
        # ADR 0060 addendum: this stage already failed before start on the candidate, with
        # nothing spent; it moves on instead (``campaign_class_fallback``).
        campaign_class_fallback.SKIP_REASON,
        # ADR 0107 amendment 2026-11-23b: a heavy stage's local candidate with no explicit
        # fallback reason; an approved spec never gains one, so the stage does not wait for it.
        campaign_heavy_guard.UNEXPLAINED_REASON,
        # A strict provider's ceiling on the image's compressed pull size is exceeded.
        campaign_image_pull.REFUSED_REASON,
        # The candidate's executor image does not declare (or cannot be shown to declare) a
        # runtime capability the stage needs, e.g. pinned-fetch manifests (``runtime_floor_skip``).
        RUNTIME_FLOOR_REASON,
    }
)


@dataclass(frozen=True)
class Skip:
    provider_id: str
    reason: str
    detail: str = ""
    # Structured cause of a licence-label or data-class skip, from the refusal's own fields
    # (never parsed from ``detail``): ``cause`` with ``labels`` or ``data_class``. Additive.
    cause: Mapping[str, Any] | None = None

    def payload(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "provider_id": self.provider_id,
            "reason": self.reason,
            "detail": self.detail,
        }
        if self.cause:  # absent keeps every earlier payload unchanged
            value.update(self.cause)
        return value


@dataclass(frozen=True)
class Decision:
    candidates: tuple[str, ...]
    chosen: str | None
    skipped: tuple[Skip, ...] = ()
    steering: dict[str, Any] | None = None
    hold_cents: int | None = None
    # Candidates whose checks were not run because an earlier one was chosen.
    not_evaluated: tuple[str, ...] = field(default=())
    # Chosen only to record the campaign budget refusal no candidate could avoid.
    budget_refusal: bool = False
    # ADR 0070: the operator placement preference rule that ordered the candidates, if any.
    preference: dict[str, Any] | None = None
    # ADR 0107: the heavy-stage guard's warning (chosen local) or refusal (waiting), if any.
    heavy_guard: dict[str, Any] | None = None
    # ADR 0148: the allocation instability record (counts per GPU class, fallback outcome).
    allocation_instability: dict[str, Any] | None = None
    # ADR 0060 addendum: the chosen candidate's class after earlier pre-start failures there.
    class_index: int = 0

    @property
    def waiting(self) -> bool:
        return self.chosen is None and any(s.reason in TRANSIENT_REASONS for s in self.skipped)

    def payload(self, stage_key: str, attempt: int) -> dict[str, Any]:
        value = {
            "stage_key": stage_key,
            "attempt": attempt,
            "candidates": list(self.candidates),
            "provider_id": self.chosen,
            "hold_cents": self.hold_cents,
            "skipped": [item.payload() for item in self.skipped],
            "not_evaluated": list(self.not_evaluated),
            "steering": self.steering,
            "budget_refusal": self.budget_refusal,
        }
        if self.preference is not None:  # absent keeps every earlier payload unchanged
            value["preference"] = self.preference
        if self.heavy_guard is not None:  # absent keeps every earlier payload unchanged
            value["heavy_guard"] = self.heavy_guard
        if self.allocation_instability is not None:  # absent unless the operator opted in
            value["allocation_instability"] = self.allocation_instability
        if self.class_index:  # absent keeps every earlier payload unchanged
            value["class_index"] = self.class_index
        return value


# -- steering ------------------------------------------------------------------------------


def _latest(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], event_type: str, stage_key: str
) -> sqlite3.Row | None:
    return connection.execute(
        """SELECT payload_json FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.stage_key')=? ORDER BY cursor DESC LIMIT 1""",
        (campaign["project_id"], event_type, campaign["id"], stage_key),
    ).fetchone()


def steering_for(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], stage_key: str
) -> dict[str, Any] | None:
    """The latest steering recorded for a stage (it replaces earlier ones), or None."""
    row = _latest(connection, campaign, STEERED_EVENT, stage_key)
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    return {"pin": payload.get("pin"), "exclude": list(payload.get("exclude") or [])}


def steered_skip(provider_id: str, steering: Mapping[str, Any] | None) -> Skip | None:
    if not steering:
        return None
    if provider_id in (steering.get("exclude") or ()):
        return Skip(provider_id, "excluded_by_steering")
    pin = steering.get("pin")
    if pin is not None and provider_id != pin:
        return Skip(provider_id, "not_pinned", f"pinned to {pin}")
    return None


def allowed_after_steering(
    candidate_ids: tuple[str, ...], pin: str | None, exclude: list[str]
) -> list[str]:
    steering = {"pin": pin, "exclude": exclude}
    return [pid for pid in candidate_ids if steered_skip(pid, steering) is None]


# -- capacity --------------------------------------------------------------------------------


def project_limits_allow(
    connection: sqlite3.Connection, project_id: str, hold: int, ahead: int = 0
) -> bool:
    """The project's concurrency and monetary limits admit one more grant of ``hold``,
    after the ``ahead`` attempts queued before it (fair FIFO, ``waiters_ahead``)."""
    limits = connection.execute(
        "SELECT * FROM execution_project_limits WHERE project_id=?", (project_id,)
    ).fetchone()
    if limits is None:
        return True  # the store refuses with a precise reason
    unresolved = connection.execute(
        """SELECT count(*) AS n FROM execution_grants WHERE project_id=?
        AND status IN ('active','cancel_requested')""",
        (project_id,),
    ).fetchone()
    return bool(
        unresolved["n"] + ahead < operator_concurrency_ceiling().admits(limits["max_concurrency"])
        and limits["held_cents"] + limits["settled_cents"] + hold <= limits["monetary_limit_cents"]
    )


def placed_not_granted(rt: Any, provider_id: str) -> int:
    """Attempts already placed on a provider that do not hold a grant yet (any campaign).

    They will take a slot as soon as their grant is issued, so placement counts them against
    the provider's free slots and does not stack a second stage behind them. An attempt of a
    blocked, paused or terminal campaign that never asked for its grant is not counted
    (ADR 0153): it issues nothing until the campaign runs again, and then its grant passes
    the provider's own slot check."""
    row = rt.one(
        f"""SELECT count(*) AS n FROM campaign_stage_attempts a
        JOIN campaigns c ON c.id=a.campaign_id
        WHERE a.provider_id=? AND a.status='reserved' AND a.grant_id IS NULL
        AND NOT {campaign_slot_reclaim.FREED_SQL}""",
        (provider_id,),
    )
    return int(row["n"]) if row else 0


def free_slots(rt: Any, ctx: Any, provider: Any, stage: NormalStage) -> int | None:
    """Free slots on a provider, or None when the provider does not bound them itself."""
    count = getattr(provider, "free_slots", None)
    if count is not None:
        slots = count(rt, ctx, stage)
        return None if slots is None else int(slots)
    probe = getattr(provider, "slot_free", None)
    if probe is not None:
        return 1 if probe(rt, ctx, stage) else 0
    return None


# -- runtime image floor -----------------------------------------------------------------------


def required_runtime_capabilities(stage: NormalStage) -> frozenset[str]:
    """The runtime capabilities the stage needs from whatever executor runs it, read from the
    spec only. A stage with a pinned ``public_artifact`` input (ADR 0097) hands the executor a
    pinned-fetch manifest, so it needs ``pinned_fetch_manifest``. A Salad candidate of a stage
    that sets ``checkpoint_every_seconds`` (ADR 0278) carries it in its runtime manifest, so it
    needs ``checkpoint_interval``. Any other stage needs none."""
    required = set()
    if any(getattr(item, "kind", None) == "public_artifact" for item in stage.inputs):
        required.add(PINNED_FETCH_MANIFEST)
    if (
        getattr(stage, "checkpoint_every_seconds", None) is not None
        and stage.provider == SALAD_PROVIDER
    ):
        required.add(CHECKPOINT_INTERVAL)
    return frozenset(required)


_SAME = object()


def placed_stage(rt: Any, ctx: Any, stage: NormalStage) -> NormalStage | None:
    """The candidate ``stage`` as its next attempt is actually placed: on the class (Salad
    profile) its recorded switches name (``campaign_class_fallback.on_current_class``), whose
    declared image capabilities are the ones that count, never the spec stage's own profile.
    A stage that needs no runtime capability is returned as is (nothing read). None when the
    placed stage cannot be read: the floor then refuses (fail closed)."""
    if not required_runtime_capabilities(stage):
        return stage
    try:
        return campaign_class_fallback.on_current_class(rt, ctx, stage.key, stage)
    except Exception:  # noqa: BLE001 - an unreadable placement is unknown, never admitted
        return None


def runtime_floor_skip(provider: Any, stage: NormalStage, placed: Any = _SAME) -> Skip | None:
    """``runtime_image_below_floor`` when the candidate ``stage`` (on its provider) needs a
    runtime capability its executor image does not declare, else None.

    ``placed`` is the stage as its attempt is actually placed (``placed_stage``): the image
    and profile whose declared capabilities are read. Left out, it is ``stage`` itself; None
    (the placed image is unknown) refuses.

    Fails closed: a provider that cannot say what its image supports (no
    ``runtime_capabilities`` hook, or it reports None) is refused for such a stage with the same
    reason, the detail saying the capability is unknown. A stage that needs no capability is
    never asked about, so its candidates and records are exactly what they were."""
    required = required_runtime_capabilities(stage)
    if not required:
        return None
    if placed is _SAME:
        placed = stage
    declared = None if placed is None else runtime_capabilities_of(provider, placed)
    if declared is None:
        return Skip(
            stage.provider,
            RUNTIME_FLOOR_REASON,
            "runtime image capability unknown; needs " + ",".join(sorted(required)),
        )
    missing = required - declared
    if missing:
        return Skip(
            stage.provider,
            RUNTIME_FLOOR_REASON,
            "runtime image does not declare " + ",".join(sorted(missing)),
        )
    return None


# -- the decision ----------------------------------------------------------------------------


def _check(
    rt: Any,
    ctx: Any,
    base: NormalStage,
    stage: NormalStage,
    exposure_open: Callable[[sqlite3.Connection], bool],
) -> Skip | None:
    """The first existing check this candidate fails, or None when it may run now."""
    from .campaign_heavy_remote import refusal_cause
    from .campaign_store import CampaignStore, DataClassConflict, LicenseRefused

    pid = stage.provider
    campaign = ctx.campaign
    try:
        provider = stage_provider(pid)
    except KeyError:
        return Skip(pid, "unregistered", "not in the provider registry")
    if pid not in base.placement_ids:
        # ADR 0058's own reservation-time check for a reroute target: registered, an unbilled
        # worker-grant provider of the stage's runtime, its stage check, trust narrowing and
        # input admission. A billable destination needs ``alternate_providers`` (approved with
        # its estimate) instead.
        with rt.connection() as connection:
            try:
                CampaignStore.check_reroute(
                    connection,
                    campaign["project_id"],
                    base,
                    pid,
                    (ctx.approval or {}).get("trust_policy_digest"),
                    spec=ctx.spec,
                    scope=(campaign["org_id"], campaign["project_id"]),
                )
            except Conflict as error:
                return Skip(pid, "reroute_refused", str(error)[:300])
    try:
        _validate_provider(stage)
    except ValueError as error:
        return Skip(pid, "provider_invalid", str(error)[:300])
    hold = stage.max_exposure_cents
    # Read before the connection: the placed profile may come from recorded switches.
    placed = placed_stage(rt, ctx, stage)
    with rt.connection() as connection:
        try:
            provider.check_stage(connection, campaign["project_id"], stage)
        except Conflict as error:
            if getattr(error, "credential_state", None) is not None:
                return Skip(pid, "credential_unavailable", str(error)[:300])
            return Skip(pid, "not_enrolled", str(error)[:300])
        # After the provider's own check, so a profile of another tenant is never consulted.
        floor = runtime_floor_skip(provider, stage, placed)
        if floor is not None:
            return floor
        try:
            CampaignStore.check_stage_inputs(
                connection,
                stage,
                provider,
                approval_digest=(ctx.approval or {}).get("trust_policy_digest"),
                spec=ctx.spec,
                scope=(campaign["org_id"], campaign["project_id"]),
            )
        except LicenseRefused as error:
            return Skip(pid, "license_label", str(error)[:300], refusal_cause(error))
        except DataClassConflict as error:
            return Skip(pid, "untrusted", str(error)[:300], refusal_cause(error))
        except Conflict as error:
            return Skip(pid, "untrusted", str(error)[:300])
        pull = campaign_image_pull.refusal_detail(campaign_image_pull.evaluate(provider, stage))
        if pull is not None:
            # Permanent, so before every wait below; after the licence and trust refusals above.
            return Skip(pid, campaign_image_pull.REFUSED_REASON, pull)
        if hold > base.max_exposure_cents:
            return Skip(pid, "over_run_cap", f"{hold} > {base.max_exposure_cents}")
        current = connection.execute(
            "SELECT budget_cap_cents, held_cents, settled_cents FROM campaigns WHERE id=?",
            (campaign["id"],),
        ).fetchone()
        committed = current["held_cents"] + current["settled_cents"]
        if committed + hold > current["budget_cap_cents"]:
            # Holds in flight may settle below their estimate and free budget; nothing held
            # means nothing can come back during this attempt.
            reason = "budget_in_flight" if current["held_cents"] > 0 else "over_campaign_budget"
            return Skip(pid, reason, f"{committed} + {hold} > {current['budget_cap_cents']}")
        if hold > 0:
            refusal = program_budget.check_admission(connection, campaign["project_id"], 0)
            if refusal is not None:
                return Skip(pid, "program_budget", refusal)
            if exposure_open(connection):
                return Skip(pid, "exposure_open", "an attempt's provider exposure is unresolved")
        # A pre-filter, not an admission: it ignores the FIFO line (``ahead``). The grant is
        # admitted only by the runner's ``issue_grant`` check, which counts earlier waiters.
        if not project_limits_allow(connection, campaign["project_id"], hold):
            return Skip(pid, "project_limits", "project concurrency or monetary limit")
    slots = free_slots(rt, ctx, provider, stage)
    if slots is not None:
        pending = placed_not_granted(rt, pid)
        if slots - pending <= 0:
            detail = f"{slots} free, {pending} placed awaiting a grant"
            # ADR 0233: name why the slots are held, when the provider can say so.
            wait = getattr(provider, "slot_wait_detail", None)
            why = getattr(provider, "slot_hold_summary", None)
            if wait is not None:
                detail += f"; {wait(rt, ctx, stage)}"
            elif why is not None:
                detail += f"; held: {why(rt)}"
            return Skip(pid, "no_free_slot", detail[:300])
    return None


def _infra(attempt: Mapping[str, Any] | None) -> bool:
    return attempt is not None and is_infra_class(attempt["failure_class"])


def reroute_due(base: NormalStage, attempts: list[Mapping[str, Any]]) -> bool:
    """True when the next attempt may use a ``reroute_providers`` target (ADR 0058): the last
    attempt was an infrastructure failure, or an earlier one moved the stage onto a target."""
    latest = attempts[-1] if attempts else None
    return _infra(latest) or (
        latest is not None and (latest["provider_id"] or base.provider) in base.reroute_ids
    )


def candidate_order(
    base: NormalStage,
    attempts: list[Mapping[str, Any]],
    order: tuple[str, ...] | None = None,
    classes: Mapping[str, int] | None = None,
) -> tuple[tuple[str, ...], dict[str, Skip]]:
    """The order the candidates are tried in for the stage's next attempt, and the candidates
    that may not be used for it at all (ADR 0060 section 5a, one list with ADR 0058).

    - A first attempt tries the stage's own provider, then ``alternate_providers``.
    - A retry after a task (scientific) failure tries first where the last attempt ran
      (ADR 0058: it stays there), then the rest in order.
    - A retry after an infrastructure failure tries the candidates not yet failed by the
      infrastructure first, in order, then those that were (ADR 0058's reroute order: the
      first untried reroute target, returning to the stage's own provider when none is left).

    A ``retry.reroute_providers`` target is used only for an infrastructure retry, or to stay
    where an earlier infrastructure retry moved the stage (``infra_retry_only`` otherwise).

    A candidate on which attempts of this stage failed before start with nothing spent
    (``prestart_no_spend``) on each of its ``classes`` (1 unless its provider offers more) is
    not used again (``prestart_failed``): the stage moves on.

    ``order`` is the candidate list an operator placement preference produced (ADR 0070), a
    permutation of ``base.candidate_ids``; the retry rules above apply on top of it."""
    ids = base.candidate_ids if order is None else order
    if sorted(ids) != sorted(base.candidate_ids):
        raise ValueError("a placement order must be a permutation of the approved candidates")
    latest = attempts[-1] if attempts else None
    excluded: dict[str, Skip] = {}
    if not reroute_due(base, attempts):
        for pid in base.reroute_ids:
            if pid not in base.placement_ids:
                excluded[pid] = Skip(pid, "infra_retry_only", "only for an infrastructure retry")
    for pid, count in sorted(campaign_class_fallback.failures(attempts, base.provider).items()):
        if pid in ids and count >= (classes or {}).get(pid, 1):
            excluded.setdefault(
                pid,
                Skip(pid, campaign_class_fallback.SKIP_REASON, "every class failed before start"),
            )
    if latest is None:
        return ids, excluded
    if _infra(latest):
        tried = {a["provider_id"] or base.provider for a in attempts if _infra(a)}
        return (
            tuple(p for p in ids if p not in tried) + tuple(p for p in ids if p in tried),
            excluded,
        )
    current = latest["provider_id"] or base.provider
    if current in ids:
        return (current, *(p for p in ids if p != current)), excluded
    return ids, excluded


def decide(
    rt: Any,
    ctx: Any,
    base: NormalStage,
    exposure_open: Callable[[sqlite3.Connection], bool],
    extra_skip: Mapping[str, Skip] | None = None,
    attempts: list[Mapping[str, Any]] | None = None,
) -> Decision:
    """Choose the first approved candidate, in ``candidate_order``, that every existing check
    admits now. Deterministic for the same recorded state and the same operator placement
    preference (ADR 0070), which is held in process from the provider file and recorded on
    each placement it orders."""
    with rt.connection() as connection:
        steering = steering_for(connection, ctx.campaign, base.key)
        heavy_result = campaign_heavy_guard.heavy(base, connection, ctx.campaign)
        guard = campaign_heavy_guard.applies(connection, ctx.campaign, base, heavy_result)
    # Ordering counts the guard's signals, so what is heavy for ordering is heavy for the guard.
    ordered, preference = campaign_placement_preference.preferred_order(base, heavy_result[1])
    history = list(attempts or ())
    failed = campaign_class_fallback.failures(history, base.provider)
    classes = {
        pid: campaign_class_fallback.class_count(stage_on_candidate(base, pid)) for pid in failed
    }
    ids, excluded = candidate_order(base, history, ordered, classes)
    # ADR 0148: an unstable GPU class at the head lets eligible candidates go first; it only
    # reorders the approved list, and every check below still runs on every candidate. The
    # strict rule (ADR 0169): only while no earlier attempt of this stage may have started, so
    # a stage never changes class after a possible start or spend.
    instability = None
    if campaign_allocation_instability.may_reorder(history):
        blocked = {
            pid: skip
            for pid in ids
            if (skip := excluded.get(pid) or steered_skip(pid, steering)) is not None
        }
        ids, instability = campaign_allocation_instability.reorder(rt, ctx, base, ids, blocked)
    # (position in ``ids``, skip): kept in candidate order however late a skip is decided.
    skips: list[tuple[int, Skip]] = []
    refusal: dict[str, Any] | None = None
    # ADR 0107 amendment 2026-11-23b: local candidates that passed every check but would land
    # with no explicit fallback reason while a remote candidate is still to be tried. They are
    # decided after the remote ones, whose outcome may explain them.
    deferred: list[tuple[int, str, NormalStage]] = []

    def skipped() -> list[Skip]:
        return [item for _, item in sorted(skips, key=lambda pair: pair[0])]

    def guard_local(pid: str, final: bool) -> tuple[Skip | None, dict[str, Any] | None, bool]:
        """(skip, warning, defer) for a local candidate of a guarded heavy stage."""
        nonlocal refusal
        codes, detail = campaign_heavy_guard.reasons(
            guard,
            base,
            pid,
            skipped(),
            steering,
            preference,
            history,
            instability=instability,
        )
        if guard.refuses_unexplained(codes, detail):
            if not final:
                return None, None, True
            refusal = campaign_heavy_guard.record(
                guard, codes, detail, refused=True, code=campaign_heavy_guard.UNEXPLAINED_REASON
            )
            return Skip(pid, campaign_heavy_guard.UNEXPLAINED_REASON, ",".join(codes)), None, False
        if guard.mode == "refuse":
            # ADR 0107: a heavy stage reached a local candidate while a remote profile is
            # registered: skip it so the stage waits (refuse) ...
            refusal = campaign_heavy_guard.record(guard, codes, detail, refused=True)
            return Skip(pid, campaign_heavy_guard.REFUSED_REASON, ",".join(codes)), None, False
        # ... or record why (warn).
        return None, campaign_heavy_guard.record(guard, codes, detail), False

    def chosen(index: int, pid: str, stage: NormalStage, warning, not_evaluated) -> Decision:
        done = skipped()
        return Decision(
            ids,
            pid,
            tuple(done),
            steering,
            stage.max_exposure_cents,
            not_evaluated,
            preference=_with_outcome(preference, pid, done),
            heavy_guard=warning,
            allocation_instability=campaign_allocation_instability.with_outcome(instability, pid),
            # ADR 0060 addendum: the class the chosen candidate runs on (0 unless earlier
            # classes of it failed before start with nothing spent).
            class_index=failed.get(pid, 0),
        )

    for index, pid in enumerate(ids):
        # ADR 0060 addendum: a candidate whose earlier classes failed before start is checked
        # (and runs) on its next class.
        stage = stage_on_candidate(base, pid)
        if pid in failed and pid not in excluded:
            # The profile the candidate's recorded pre-start switches name (ADR 0151 events).
            stage = campaign_class_fallback.on_current_class(rt, ctx, base.key, stage)
        skip = (
            excluded.get(pid)
            or steered_skip(pid, steering)
            or (extra_skip or {}).get(pid)
            or _check(rt, ctx, base, stage, exposure_open)
        )
        warning = None
        if skip is None and guard is not None and guard.is_local(pid):
            later_remote = any(guard.is_remote(other) for other in ids[index + 1 :])
            skip, warning, defer = guard_local(pid, final=not later_remote)
            if defer:
                deferred.append((index, pid, stage))
                continue
        if skip is None:
            # A deferred local candidate was passed over for this one: say so.
            for position, other, _ in deferred:
                skips.append(
                    (
                        position,
                        Skip(other, campaign_heavy_guard.UNEXPLAINED_REASON, "remote_not_tried"),
                    )
                )
            return chosen(index, pid, stage, warning, ids[index + 1 :])
        skips.append((index, skip))
    for index, pid, stage in deferred:
        skip, warning, _ = guard_local(pid, final=True)
        if skip is None:
            return chosen(index, pid, stage, warning, ())
        skips.append((index, skip))
    done = skipped()
    return Decision(
        ids,
        None,
        tuple(done),
        steering,
        preference=_with_outcome(preference, None, done),
        heavy_guard=refusal,
        allocation_instability=campaign_allocation_instability.with_outcome(instability, None),
    )


def _with_outcome(
    preference: dict[str, Any] | None, chosen: str | None, skipped: list[Skip]
) -> dict[str, Any] | None:
    """A default-policy record also says where the attempt went and why it fell back (ADR 0088):
    the candidates tried before the chosen one, each with the check that skipped it. An operator
    rule's record is left exactly as it was."""
    if preference is None or preference.get("source") != "default_policy":
        return preference
    return {
        **preference,
        "chosen": chosen,
        "fell_back": [item.payload() for item in skipped],
    }


def failure_reason(decision: Decision) -> str:
    """The stage failure for a decision no candidate can ever pass, in the single-provider
    vocabulary where one applies."""
    # ADR 0107 amendment 2026-11-23b: a local candidate passed every check and only the guard
    # refused it, so the guard is what left no candidate.
    if any(item.reason == campaign_heavy_guard.UNEXPLAINED_REASON for item in decision.skipped):
        return campaign_heavy_guard.UNEXPLAINED_REASON
    # Candidates that could never serve this attempt do not change the verdict.
    reasons = {item.reason for item in decision.skipped} - {
        "excluded_by_steering",
        "not_pinned",
        "infra_retry_only",
    }
    if campaign_class_fallback.SKIP_REASON in reasons:
        # ADR 0060 addendum: budget and policy causes on the candidates left are reported
        # first; the exhausted fallback is the verdict when nothing else refused.
        others = reasons - {campaign_class_fallback.SKIP_REASON}
        if not others:
            return campaign_class_fallback.EXHAUSTED
        reasons = others
    if "resource_limit_last_attempt" in reasons:
        # ADR 0067: budget and policy causes are reported first; the resource limit is the
        # verdict only when it is what left no candidate (every skip stays on the record).
        others = reasons - {"resource_limit_last_attempt"}
        if not others & {
            "over_campaign_budget",
            "over_run_cap",
            "plan_mismatch",
            "untrusted",
            "license_label",
            "not_enrolled",
        }:
            return "resource_limit_no_provider"
        reasons = others
    if reasons and reasons <= {"untrusted", "license_label"}:
        return "input_not_admitted"
    if reasons == {RUNTIME_FLOOR_REASON}:
        return RUNTIME_FLOOR_REASON  # every candidate's image is below the stage's floor
    if reasons and reasons <= {"unregistered", "provider_invalid", "reroute_refused"}:
        return "provider_unavailable"
    return "no_eligible_provider"


# -- records ---------------------------------------------------------------------------------


def recorded(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], stage_key: str, attempt: int
) -> dict[str, Any] | None:
    """The placement recorded for one attempt number of a stage, or None."""
    row = connection.execute(
        """SELECT payload_json FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.stage_key')=?
        AND json_extract(payload_json,'$.attempt')=? ORDER BY cursor DESC LIMIT 1""",
        (campaign["project_id"], PLACED_EVENT, campaign["id"], stage_key, attempt),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])


def placements(connection: sqlite3.Connection, campaign: Mapping[str, Any]) -> list[dict]:
    """Every recorded placement of a campaign, oldest first (status and receipts)."""
    rows = connection.execute(
        """SELECT payload_json, created_at FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=? ORDER BY cursor""",
        (campaign["project_id"], PLACED_EVENT, campaign["id"]),
    ).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        payload.pop("campaign_id", None)
        out.append({**payload, "recorded_at": row["created_at"]})
    return out


def final_refusal(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], stage_key: str
) -> dict[str, Any] | None:
    """The refusal that ended a stage because no candidate could ever pass (each candidate's
    skip reason, for example ``over_run_cap``), or None. Receipts carry it, since a refused
    stage has no attempt to hang a placement on."""
    row = connection.execute(
        """SELECT payload_json, created_at FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.stage_key')=?
        AND json_extract(payload_json,'$.final') = 1 ORDER BY cursor DESC LIMIT 1""",
        (campaign["project_id"], WAITING_EVENT, campaign["id"], stage_key),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    return {
        "attempt": payload.get("attempt"),
        "candidates": payload.get("candidates"),
        "skipped": payload.get("skipped", []),
        "steering": payload.get("steering"),
        "recorded_at": row["created_at"],
    }


def status_view(connection: sqlite3.Connection, campaign: Mapping[str, Any]) -> list[dict]:
    """Per stage with candidates: the candidates, current steering, every recorded placement
    and, while it waits, the latest reasons. Read-only."""
    from .campaign_models import normalize, parse_spec_json

    try:
        normal = normalize(parse_spec_json(campaign["spec_json"]))
    except Exception:  # noqa: BLE001 - a status read never fails on a stored spec
        return []
    recorded_all = placements(connection, campaign)
    view = []
    for stage in normal.stages:
        if not stage.has_candidates:
            continue
        waiting = _latest(connection, campaign, WAITING_EVENT, stage.key)
        mine = [item for item in recorded_all if item.get("stage_key") == stage.key]
        last_wait = None if waiting is None else json.loads(waiting["payload_json"])
        if last_wait is not None and mine and mine[-1]["attempt"] >= last_wait.get("attempt", 0):
            last_wait = None  # placed since it last waited
        view.append(
            {
                "stage_key": stage.key,
                "candidates": list(stage.candidate_ids),
                "infra_retry_only": [p for p in stage.reroute_ids if p not in stage.placement_ids],
                "steering": steering_for(connection, campaign, stage.key),
                "placements": mine,
                "waiting": None
                if last_wait is None
                else {"attempt": last_wait.get("attempt"), "skipped": last_wait.get("skipped")},
            }
        )
    return view


def preference_view(campaign: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only (ADR 0070): the operator placement preference and the stages it covers."""
    from .campaign_models import normalize, parse_spec_json

    try:
        stages = normalize(parse_spec_json(campaign["spec_json"])).stages
    except Exception:  # noqa: BLE001 - a status read never fails on a stored spec
        stages = ()
    return campaign_placement_preference.status_view(stages)
