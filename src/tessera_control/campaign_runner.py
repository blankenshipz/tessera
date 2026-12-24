"""Server-side campaign runner (ADR 0038).

``CampaignRunner.tick()`` is synchronous and idempotent: every decision is re-derived from
database rows. A delegated step is *intent* (own transaction), *effect* (the ordinary
store call, which completes the intent in the same transaction) and *advance* (this
module updates stage/attempt rows). A completed intent is found again on the next tick and
re-applied, so a crash between effect and advance loses nothing. The runner never starts
containers or calls a provider: workers do that through the existing worker routes.

The core is provider-neutral (ADR 0040): everything a compute provider decides (scaffolding,
grants, observation, cancel, settlement, receipt fields) goes through the
``campaign_providers.ComputeProvider`` protocol, and ``CampaignRunner`` is the narrow
``RunnerServices`` facade a provider may use. No stage is routed by comparing provider ids.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import campaign_bookkeeping_hold as bookkeeping
from . import campaign_class_fallback as class_fallback
from . import campaign_first_step_requeue as first_step
from . import campaign_heavy_guard as heavy_guard
from . import campaign_held_reason as held_reasons
from . import campaign_hold, campaign_reconciled_unknown, provider_trust
from . import campaign_holdout as holdout
from . import campaign_image_pull as image_pull
from . import campaign_placement as placement
from . import campaign_salad_fallback as salad_fallback
from . import campaign_salad_lease_cap as lease_cap
from . import campaign_stage_isolation as isolation
from . import campaign_startup_retry as startup_retry
from . import execution_frames as frames
from . import late_bound_inputs as late_bound
from . import runner_faults as faults
from .artifact_lineage import edge_would_cycle
from .artifact_manifests import grant_manifest_is_partial
from .campaign_autoreconcile import (
    MAX_AUTO_REQUEUES,
    NOT_STARTED,
    NotStarted,
    assess,
    not_started_count,
    repeat_count,
)
from .campaign_checkpoint import (
    CHECKPOINT_EVENT,
    COMPOSED_EVENT,
    REFUSED_EVENT,
    composed_checkpoint,
    ever_composed,
    placed_image,
    refused_checkpoint,
    retry_checkpoint,
    retry_checkpoint_from,
    salvaged_checkpoint,
)
from .campaign_delegation import FORWARD_LEGAL_STATUSES, REDUCE_ONLY_STEPS, approver_is_live
from .campaign_exit_without_report import EXIT_REPORT_GRACE_SECONDS
from .campaign_exit_without_report import assess as assess_unreported_exit
from .campaign_exited_resolve import (
    UploadProgress,
    exit_recorded_at,
    hold_deadline,
    release_grant,
    uploads_arriving,
)
from .campaign_exited_resolve import assess as assess_exited
from .campaign_failure_origin import (
    ATTEMPT_ORIGIN_EVENT,
    STOP_ORIGIN_EVENT,
    attempt_origin_payload,
    refusal_class,
    stop_origin_payload,
)
from .campaign_held_reason import (
    HOLDOUT_RELEASED,
    IN_PLACE_RETRY,
    INFRA_RETRIES_EXHAUSTED,
    retry_reason,
)
from .campaign_infra_retry import (
    GUARDIAN_CLOSED_NO_OUTPUT_CLASSES,
    INFRA_ALLOCATION_TIMEOUT,
    INFRA_CONTAINER_KILLED,
    INFRA_RECONCILED_RETRYABLE,
    INFRA_RESOURCE_LIMIT,
    INFRA_SALAD_CUSTODY_UNEXPLAINED,
    INFRA_SALAD_STOPPED_NO_OUTPUT,
    PLACEMENT_RETRY_CLASSES,
    REALLOCATED_PRECUSTODY,
    RESOURCE_LIMIT_CLASSES,
    RETRYABLE_RECONCILE_EVENT,
    SALAD_INTERRUPTED,
    STARTUP_BACKOFF_CLASSES,
    STARTUP_POOL_CLASSES,
    infra_attempts,
    is_infra_class,
    reallocation_attempts,
    resource_limit_stop,
)
from .campaign_io import (
    IoEntry,
    output_entries,
    resolve_artifact,
    resolve_artifact_folder,
    write_io,
)
from .campaign_leased_hold import (
    CONFIRMED_EXIT,
    HELD,
    OBSERVED,
    expired_leased,
    held_evidence,
    record_slot_held,
)
from .campaign_metric_verification import (
    METRICS_INCOMPLETE,
    metric_failure_detail,
    metric_problems,
)
from .campaign_models import (
    EXPERIMENT_CEILING_CENTS,
    FAILURE_CLASSES,
    GRANT_SETTLE_MARGIN_SECONDS,
    SALAD_NOT_PASSED_CLASSES,
    TERMINAL_CAMPAIGN,
    NormalSpec,
    NormalStage,
    custody_inputs,
    needs_composition,
    normalize,
    parse_spec_json,
    placement_candidates,
    spec_digest,
    stage_input_class,
    stage_on_candidate,
    stage_provider,
)
from .campaign_providers import (
    Waiting,
    provider_ids,
)
from .campaign_receipt_revisions import append_receipt_revision
from .campaign_receipts import (
    CODE_GRANTED_EVENT,
    LINEAGE_CYCLE_EVENT,
    build_receipt,
    code_delivery,
    code_summary,
    transfer_violations,
)
from .campaign_release_scope import (
    RELEASE_WAITING_EVENT,
    EmitIndex,
    free_idle_campaign_releases,
    freed_by_pause,
    holder_refusal,
    idle_holders,
    release_waiters_ahead,
)
from .campaign_salad_stop_retry import (
    CONTROL_FENCE_RULE,
    CUSTODY_RESUBMIT_RULE,
    NOT_CUSTODY_SHAPE,
    STOPPED_NO_OUTPUT_RULE,
    control_fence_nothing_ran_refusal,
    control_fence_retry_detail,
    custody_resubmit_detail,
    custody_resubmit_refusal,
    stopped_no_output_refusal,
)
from .campaign_salad_stop_retry import retry_detail as stopped_no_output_detail
from .campaign_settlement import (
    BASES,
    FrameSettlement,
    SettlementRefused,
    settle_frame,
    validate_amount,
)
from .campaign_slot_reclaim import (
    EXPIRED_UNCLAIMED_GRANT,
    NOT_STARTED_EVIDENCE,
    PAUSED_UNLEASED_GRANT,
    SLOT_REACQUIRED_EVENT,
    STUCK_CAMPAIGN,
    UNLEASED_RELEASE_DETAILS,
    UNLEASED_RELEASE_KINDS,
    idle_slot_holders,
    record_freed_slots,
    record_slot_freed,
    releasable_unleased_grant,
    unclaimed_candidates,
    unclaimed_expired_grant,
    unleased_release_reason,
    waiters_ahead,
)
from .campaign_stage_failure_stop import is_stage_failure_stop, keeps_retry
from .campaign_steps import (
    GENERATION_WIDTH,
    DelegationLapsed,
    StepExecutor,
    StepFailed,
    StepHeld,
    StepResult,
    StepTransient,
)
from .campaign_store import CampaignStore, LicenseRefused
from .campaign_unclaimed import Refused, Unclaimed, automatic_count
from .campaign_unclaimed import assess as assess_unclaimed
from .campaign_unclaimed_recovery import request as unclaimed_request
from .campaign_unclaimed_recovery import requested as unclaimed_requested
from .code_approval import snapshot_code_approval
from .data_class import DataClassRefused
from .execution import reconcile_grant_row
from .experiment_budgets import budget_status
from .external_operations import current_operation_reconciliation
from .grant_release import campaign_actor, release_expired_terminal_grants
from .image_provenance import IMAGE_PROVENANCE_EVENT, image_provenance
from .plan_seals import PlanSealRefused
from .provider_fetch_record import OUTPUT_NAME as PROVIDER_FETCH_OUTPUT
from .remote_execution_models import TargetPolicy
from .research_modules import ModulePinRefused, check_spec_module
from .snapshot_composition import composed_inventory
from .sqlite_diagnostics import log_sqlite_error, loop_error_label
from .store import Conflict, Forbidden, NotFound, _parse_utc, _utc_string, canonical_digest
from .workspace import inventory_digest

# v0.149.0: why a not-passed Salad attempt was not retried by a stop-retry rule.
STOP_RETRY_REFUSED_EVENT = "campaign.salad_stop_retry_refused"

log = logging.getLogger("tessera.campaign_runner")

# After an idle sweep pass that found nothing, the next one waits for state to move or this long.
IDLE_SWEEP_RECHECK_SECONDS = 120
MAX_STEPS_PER_TICK = 64
# ADR 0157: automatic reconciles of unclaimed attempts one campaign may apply (0 disables).
DEFAULT_UNCLAIMED_AUTORECONCILE_LIMIT = 2
MAX_UNCLAIMED_AUTORECONCILE_LIMIT = 10
MAX_STAGE_LOOPS = 12
# The attempt-number range of campaign_stage_attempts.
MAX_ATTEMPT_NUMBERS = 5
# One per (campaign, provider, step, class): a refusal that escaped a provider evidence hook.
EVIDENCE_PASS_FAILED_EVENT = "campaign.evidence_pass_failed"
# One per (campaign, stage, class): an error one stage raised; the pass goes on to the next stage.
STAGE_RUNNER_ERROR_EVENT = "campaign.stage_runner_error"
# The runner breaker: this many consecutive drives of one campaign that raised the same error
# class block the campaign (reduce-only, holds kept) with ``runner_error:<Class>``.
RUNNER_ERROR_EVENT = "campaign.runner_error"
RUNNER_ERROR_PREFIX = "runner_error:"
RUNNER_ERROR_THRESHOLD = 10
# One per (campaign, class): a cancelling campaign that keeps raising one error class. It is
# never blocked (the cancel keeps replaying its reduce-only steps); this only makes it visible.
CANCEL_RUNNER_ERROR_EVENT = "campaign.cancel_runner_error"
# A stored spec the current code cannot read, or that no longer re-digests to the approved
# digest, blocks a running campaign (``campaign.blocked`` with one of these reasons) instead
# of failing it: every attempt, grant and hold stays for a person and nothing new starts. A
# campaign in another live status keeps its status and gets one ``STORED_SPEC_EVENT``.
STORED_SPEC_UNREADABLE = "stored_spec_unreadable"
STORED_SPEC_DIGEST_MISMATCH = "spec_digest_mismatch"
STORED_SPEC_REASONS = (STORED_SPEC_UNREADABLE, STORED_SPEC_DIGEST_MISMATCH)
STORED_SPEC_EVENT = "campaign.stored_spec_unverified"
_STORED_SPEC_MAX_LOCATIONS = 5
# A blocked or paused campaign that keeps raising one error class: recorded once per
# (campaign, status, class); a blocked one's drive also backs off. Its status is not changed.
STUCK_RUNNER_ERROR_EVENT = "campaign.stuck_runner_error"
# A provider's pre-stage hook (``after_tick``, ``evidence_pass``) raised: recorded once per
# (campaign, hook, provider, class); the stages of the pass still run.
HOOK_RUNNER_ERROR_EVENT = "campaign.hook_runner_error"
# The back-off of an already blocked campaign that keeps raising one error class: doubling,
# bounded. A cancelling campaign is never backed off (its cancel runs every pass).
STUCK_BACKOFF_SECONDS = 30.0
MAX_STUCK_BACKOFF_SECONDS = 300.0
# Step slot of a snapshot release renewed before its grant is issued (ADR 0048).
RELEASE_RENEWAL_ORDINAL = 2
RELEASE_SLACK_SECONDS = 120
RELEASE_MAX_SECONDS = 23 * 3600
SETTLE_MARGIN_SECONDS = GRANT_SETTLE_MARGIN_SECONDS
MAX_LINEAGE_EDGES = 256
# A derived_from edge the runner left out because it would close a loop in the project's lineage.
LINEAGE_CYCLE_CODE = "lineage_cycle_skipped"

TERMINAL_STAGE = frozenset(
    {"succeeded", "failed", "refused_budget", "blocked_unknown", "cancelled", "skipped"}
)
DEAD_STAGE = frozenset({"failed", "refused_budget", "blocked_unknown", "cancelled", "skipped"})
TERMINAL_ATTEMPT = frozenset(
    {
        "succeeded",
        "failed_transient",
        "failed_permanent",
        "unknown",
        "refused_budget",
        "cancelled",
    }
)
# The stage status a stranded ``blocked_unknown`` stage takes from its latest ended attempt;
# any other ended attempt hands the stage back to ``_advance_stage`` as ``preparing``.
_REPAIR_TARGET = {
    "failed_permanent": "failed",
    "refused_budget": "refused_budget",
    "cancelled": "skipped",
}
# Past the exit: the statuses in which a passed attempt is verified (ADR 0237).
VERIFIED_ATTEMPT = frozenset({"exited", "collected", "resolved", "measured", "reconciled"})
# A parallel campaign's stage waiting for its ``max_parallel_stages`` bound, and the reason a
# reservation waits while other stages' in-flight holds fill the campaign cap.
PARALLEL_WAITING_EVENT = "campaign.stage_waiting_parallel"
PARALLEL_BUDGET_WAIT = "sibling_holds_fill_cap"
ACTIVE_ATTEMPT = frozenset(
    {
        "reserved",
        "granted",
        "admitted",
        "running",
        "exited",
        "collected",
        "resolved",
        "measured",
        "reconciled",
    }
)
_COMPARE = {
    "lt": lambda a, b: a < b,
    "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
}


@dataclass(frozen=True)
class TickReport:
    actions: tuple[str, ...]
    campaigns: int


class _ExposureBlocked(Exception):
    """Raised inside the reserve transaction when provider exposure blocks a positive hold."""


class _LeaseLost(Exception):
    """Internal: another runner holds the lease; abandon the rest of this tick."""


# One class for the runner and for providers: a provider's ``Waiting`` is the runner's wait.
_Waiting = Waiting
_BASES = BASES


@dataclass
class _Ctx:
    campaign: dict[str, Any]
    spec: NormalSpec
    approval: dict[str, Any] | None
    generation: int


@dataclass(frozen=True)
class StoredSpecVerdict:
    """Whether a stored spec reads and re-digests under the current code.

    ``detail`` is closed: an error class, a count, pydantic error types and field locations
    (integers and field names only), never a value from the spec."""

    spec: NormalSpec | None
    reason: str | None
    detail: dict[str, Any]


def _location(loc: tuple[Any, ...]) -> str:
    parts = [
        str(part)
        for part in loc
        if isinstance(part, int) or (isinstance(part, str) and part.isidentifier())
    ]
    return ".".join(parts)[:120]


def verify_stored_spec(spec_json: Any, stored_digest: Any) -> StoredSpecVerdict:
    """Parse, re-digest and normalize a stored spec exactly as the runner does.

    Pure and read-only; shared by the runner's load and the read-only deploy check so both
    apply the same rule. Any parse failure is ``stored_spec_unreadable``; a spec that parses
    but hashes to another digest is ``spec_digest_mismatch``."""
    try:
        model = parse_spec_json(spec_json)
        digest = spec_digest(model)
        spec = normalize(model)
    except ValidationError as error:
        errors = error.errors(include_url=False, include_input=False, include_context=False)
        return StoredSpecVerdict(
            None,
            STORED_SPEC_UNREADABLE,
            {
                "error_class": "ValidationError",
                "error_count": len(errors),
                "error_types": sorted({str(item.get("type", ""))[:40] for item in errors})[
                    :_STORED_SPEC_MAX_LOCATIONS
                ],
                "locations": [
                    _location(tuple(item.get("loc", ())))
                    for item in errors[:_STORED_SPEC_MAX_LOCATIONS]
                ],
            },
        )
    except Exception as error:  # noqa: BLE001 - any parse failure is an unreadable spec
        return StoredSpecVerdict(
            None, STORED_SPEC_UNREADABLE, {"error_class": type(error).__name__[:80]}
        )
    if digest != stored_digest:
        return StoredSpecVerdict(None, STORED_SPEC_DIGEST_MISMATCH, {})
    return StoredSpecVerdict(spec, None, {})


def _is_busy(error: sqlite3.OperationalError) -> bool:
    """Lock contention is transient; any other operational error is classified by the tick
    (``runner_faults``): a brief I/O error or a host fault is never a campaign's."""
    return faults.classify(error) == faults.CONTENTION


def _iso(value: datetime) -> str:
    return _utc_string(value.replace(microsecond=0))


def _approval_digest(approval: dict[str, Any] | None) -> str | None:
    """The digest of a snapshot's recorded code approval (its files, approver, decision class
    and time), so the grant names which approval stood without copying file paths."""
    if approval is None:
        return None
    return canonical_digest({k: v for k, v in approval.items() if k != "valid"})


def _approval_expiry(ctx: _Ctx) -> datetime | None:
    return None if ctx.approval is None else _parse_utc(ctx.approval["expires_at"])


class CampaignRunner:
    # ADR 0158: control-clock seconds after a watcher-reported exit before the attempt may be
    # closed without a run report (validated against the closed bounds on every use).
    exit_report_grace_seconds: int = EXIT_REPORT_GRACE_SECONDS

    def __init__(
        self,
        state_dir: Path,
        *,
        now: Callable[[], datetime] | None = None,
        holder_id: str | None = None,
        lease_seconds: int = 30,
        scheduler: bool = True,
        unclaimed_autoreconcile_limit: int = DEFAULT_UNCLAIMED_AUTORECONCILE_LIMIT,
    ) -> None:
        if (
            type(unclaimed_autoreconcile_limit) is not int
            or not 0 <= unclaimed_autoreconcile_limit <= MAX_UNCLAIMED_AUTORECONCILE_LIMIT
        ):
            raise ValueError(
                "unclaimed_autoreconcile_limit must be an integer in "
                f"0..{MAX_UNCLAIMED_AUTORECONCILE_LIMIT}"
            )
        self.unclaimed_autoreconcile_limit = unclaimed_autoreconcile_limit
        self.state_dir = Path(state_dir)
        self.store = CampaignStore(self.state_dir)
        self.steps = StepExecutor(self.store, self.state_dir)
        self.now = now or (lambda: datetime.now(UTC))
        self.holder_id = holder_id or "runner_" + uuid.uuid4().hex
        self.lease_seconds = lease_seconds
        self.scheduler = scheduler
        self.provider_state: dict[str, Any] = {}
        self._budget = 0
        self._executed = False
        self._actions: list[str] = []
        # Settlements refused because the attempt's provider is not registered: recorded in
        # their own transaction once the refused one has rolled back (attempt -> provider).
        self._settlement_blocked: dict[str, str | None] = {}
        # Where the next expired-grant release scan carries on (ADR 0048).
        self._release_cursor: tuple[str, str] | None = None
        # ADR 0233: the reconciled-unknown sweep's cursor and per-attempt backoff.
        self._reconciled_unknown = campaign_reconciled_unknown.SweepState()
        # Where the next idle-holder reconcile sweep carries on (ADR 0153).
        self._idle_cursor: str | None = None
        # Which open output uploads are still gaining bytes (ADR 0064).
        self.upload_progress = UploadProgress()
        # The runner breaker: campaign -> {error class: consecutive drives that raised it}.
        # In memory; a clean drive clears the campaign's entry.
        self._error_streaks: dict[str, dict[str, int]] = {}
        # Error classes the stages of the current drive raised (isolated per stage).
        self._drive_errors: set[str] = set()
        # Already blocked campaigns that keep raising one error class: campaign ->
        # (not before, current delay, (status, revision) when it was set). Any change to the
        # campaign row (a person's re-approval or cancel) lifts it.
        self._stuck_backoff: dict[str, tuple[datetime, float, tuple[Any, Any]]] = {}
        # ADR 0234: campaign -> stages whose reservation waited on an unknown outcome this pass.
        self._reserve_waiting: dict[str, set[str]] = {}
        # The host-fault pause (``runner_faults``): no campaign is driven before it ends.
        self._host_paused_until: datetime | None = None
        self._host_pause_seconds = faults.HOST_PAUSE_SECONDS
        self._host_alarmed = False
        self._io_streak = 0
        self._tick_io = False

    # -- tick -----------------------------------------------------------------------

    def tick(self) -> TickReport:
        """One runner pass, under the host-fault classification (``runner_faults``): a host
        fault pauses every campaign without counting toward any breaker, a streak of ticks
        that each saw a brief I/O error becomes one, and a clean tick clears the alarm."""
        now = self.now()
        if self._host_paused_until is not None and now < self._host_paused_until:
            return TickReport(("host_paused",), 0)
        self._tick_io = False
        try:
            report = self._tick()
        except faults.HostFault as fault:
            return self._host_fault(fault.kind, fault.error_class)
        except (sqlite3.OperationalError, OSError) as error:
            kind = self._classify(error)
            if kind == faults.ENVIRONMENT:
                return self._host_fault(faults.fault_kind(error), type(error).__name__)
            if kind not in (faults.IO, faults.TRANSIENT):
                raise
            log.warning("campaign runner tick deferred: %s", faults.fault_kind(error))
            log_sqlite_error(error, label="runner_tick", logger=log)
            self._tick_io = self._tick_io or kind == faults.IO
            report = TickReport((*self._actions, f"deferred:{faults.fault_kind(error)}"), 0)
        if self._tick_io:
            self._io_streak += 1
            if self._io_streak >= faults.IO_STREAK_LIMIT:
                return self._host_fault("disk_io_error", "OperationalError", report)
            return report
        self._io_streak = 0
        self._host_paused_until = None
        self._host_pause_seconds = faults.HOST_PAUSE_SECONDS
        if self._host_alarmed and faults.HOST_ALARM.clear():
            report = TickReport((*report.actions, "host_fault_cleared"), report.campaigns)
        self._host_alarmed = False
        return report

    def _host_fault(
        self, kind: str, error_class: str, report: TickReport | None = None
    ) -> TickReport:
        """Raise the host alarm (once per spell) and pause all work; no campaign is touched,
        counted or blocked, so nothing needs re-approval when the host recovers."""
        now = self.now()
        faults.HOST_ALARM.raise_alarm(kind, error_class, now)
        self._host_alarmed = True
        self._io_streak = 0
        self._host_paused_until = now + timedelta(seconds=self._host_pause_seconds)
        self._host_pause_seconds = min(self._host_pause_seconds * 2, faults.MAX_HOST_PAUSE_SECONDS)
        actions = report.actions if report is not None else tuple(self._actions)
        return TickReport((*actions, f"host_fault:{kind}"), 0)

    def _tick(self) -> TickReport:
        self._actions = []
        self._budget = MAX_STEPS_PER_TICK
        try:
            with self.store.runner_connection() as connection:
                if not self._lease(connection):
                    return TickReport((), 0)
                ids = [row["id"] for row in self.store.runnable_campaigns(connection)]
        except Forbidden:
            return TickReport((), 0)
        if self._schedule():
            with self.store.runner_connection() as connection:
                ids = [row["id"] for row in self.store.runnable_campaigns(connection)]
        try:
            self._release_expired_grants()
            # The two reconcile sweeps are backstops for state that already changed; on an idle
            # fleet they ran a write transaction and their event scans every tick for nothing.
            # After a pass that found nothing they wait until the control log or a campaign
            # moves (or IDLE_SWEEP_RECHECK_SECONDS pass), so an idle tick takes no sweep lock.
            marker = self._idle_marker()
            if marker is None or marker != self._quiet_marker or self._quiet_due():
                before = len(self._actions)
                # A pass counts as a whole cycle only if BOTH sweeps start and end at the start
                # of their rotation (the idle-release cursor is None, the reconciled-unknown
                # cursor is ""); a later page is never skipped for the quiet wait.
                whole_cycle = self._idle_cursor is None and self._reconciled_unknown.cursor == ""
                self._sweep_busy = False
                self._free_idle_releases()
                # ADR 0233: a reconciled unknown attempt settles in a campaign of any status.
                self._actions.extend(
                    campaign_reconciled_unknown.sweep(self, self._reconciled_unknown)
                )
                quiet = (
                    whole_cycle
                    and not self._sweep_busy  # a busy store swept nothing
                    and len(self._actions) == before
                    and self._idle_cursor is None
                    and self._reconciled_unknown.cursor == ""
                )
                self._quiet_marker = marker if quiet else None
                self._quiet_since = self.now()
        except _LeaseLost:
            self._actions.append("lease_lost")
            return TickReport(tuple(self._actions), len(ids))
        for stale in set(self._error_streaks) - set(ids):
            del self._error_streaks[stale]
        for stale in set(self._stuck_backoff) - set(ids):
            del self._stuck_backoff[stale]
        for campaign_id in ids:
            if self._budget <= 0:
                break
            if self._backing_off(campaign_id):
                self._actions.append(f"backoff:{campaign_id}")
                continue
            self._drive_errors = set()
            raised: str | None = None
            try:
                try:
                    self._drive(campaign_id)
                finally:
                    self._record_blocked_settlements()
            except _LeaseLost:
                self._actions.append("lease_lost")
                break
            except faults.HostFault:
                raise  # the host cannot do work: no campaign is counted (``tick``)
            except (StepTransient, sqlite3.OperationalError, OSError) as error:
                kind = error.kind if isinstance(error, StepTransient) else self._classify(error)
                if kind == faults.ENVIRONMENT:
                    raise faults.HostFault(faults.fault_kind(error), type(error).__name__) from None
                if isinstance(error, sqlite3.OperationalError) and kind == faults.DETERMINISTIC:
                    # A schema or SQL fault is not contention: record it, never defer it.
                    log.error("campaign %s database error: %s", campaign_id, error)
                    self._actions.append(f"error:{campaign_id}:OperationalError")
                    raised = "OperationalError"
                elif isinstance(error, OSError) and kind in (
                    faults.DETERMINISTIC,
                    faults.TRANSIENT,
                ):
                    # A filesystem error the drive's preamble raised (a step's comes wrapped as
                    # a StepTransient or StepFailed) has no replay bound here: counted, never
                    # deferred uncounted, so a repeating one blocks the campaign.
                    log.error(
                        "campaign %s runner error: %s (%s)",
                        campaign_id,
                        type(error).__name__,
                        faults.fault_kind(error),
                    )
                    self._actions.append(f"error:{campaign_id}:{type(error).__name__}")
                    raised = type(error).__name__
                else:
                    # A brief I/O error is the host's (its streak is counted per tick), never
                    # the campaign's.
                    self._tick_io = self._tick_io or kind == faults.IO
                    # A deferral is not a clean drive and clears no streak. Contention counts
                    # nothing; a deterministic replay (a reduce-only step's non-transient
                    # error) counts its class, and errors earlier stages recorded in this
                    # pass count either way. A StepTransient's message names the step and
                    # the underlying class only.
                    log.warning(
                        "campaign %s step deferred: %s",
                        campaign_id,
                        str(error)[:200]
                        if isinstance(error, StepTransient) and str(error)
                        else type(error).__name__,
                    )
                    log_sqlite_error(error, label=f"step_deferred:{campaign_id}", logger=log)
                    self._actions.append(f"deferred:{campaign_id}")
                    deterministic = (
                        isinstance(error, StepTransient)
                        and error.deterministic
                        and error.error_class
                    )
                    self._count_drive(campaign_id, deterministic or None, complete=False)
                    continue
            except _Waiting:
                # A wait neither counts nor clears a streak (errors earlier stages recorded in
                # this pass still count).
                log.error("campaign %s runner error: %s", campaign_id, "Waiting")
                self._actions.append(f"error:{campaign_id}:Waiting")
                self._count_drive(campaign_id, None, complete=False)
                continue
            except Exception as error:  # noqa: BLE001 - one campaign must not stop the others
                log.error("campaign %s runner error: %s", campaign_id, type(error).__name__)
                self._actions.append(f"error:{campaign_id}:{type(error).__name__}")
                raised = type(error).__name__
            self._count_drive(campaign_id, raised)
        # Optional tick-level provider upkeep (``sweep``), for example confirming late
        # settlements of finished campaigns.
        for provider_id in provider_ids():
            sweep = getattr(stage_provider(provider_id), "sweep", None)
            if sweep is None:
                continue
            try:
                try:
                    sweep(self)
                finally:
                    self._record_blocked_settlements()
            except _LeaseLost:
                self._actions.append("lease_lost")
                break
            except StepTransient:
                pass
            except sqlite3.OperationalError as error:
                if not _is_busy(error):
                    log.error("provider %s sweep database error: %s", provider_id, error)
                    raise
        return TickReport(tuple(self._actions), len(ids))

    def _release_expired_grants(self) -> None:
        """Free the slot of every expired grant whose confirmed exit is recorded (ADR 0048)."""
        try:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                released, self._release_cursor = release_expired_terminal_grants(
                    connection, now=self.now(), after=self._release_cursor
                )
        except sqlite3.OperationalError as error:
            if not _is_busy(error):
                raise
            return
        for item in released:
            self._actions.append(f"grant_released:{item['grant_id']}")

    _quiet_marker: tuple[Any, ...] | None = None
    _sweep_busy = False
    _quiet_since: datetime | None = None

    def _idle_marker(self) -> tuple[Any, ...] | None:
        """A cheap read-only marker of anything the idle sweeps depend on: the newest event
        cursor and the newest campaign, attempt and grant change. None when it cannot be read
        (the sweeps then run, as before)."""
        from .store import _connect

        connection = None
        try:
            connection = _connect(self.store.database_path)
            return tuple(
                tuple(tuple(row) for row in connection.execute(sql).fetchall())
                for sql in (
                    "SELECT COALESCE(MAX(cursor), 0) FROM events",
                    "SELECT status, COUNT(*), COALESCE(MAX(updated_at), '') "
                    "FROM campaigns GROUP BY status ORDER BY status",
                    "SELECT status, COUNT(*), COALESCE(MAX(updated_at), '') "
                    "FROM campaign_stage_attempts GROUP BY status ORDER BY status",
                    "SELECT status, COUNT(*), COALESCE(MAX(updated_at), '') "
                    "FROM execution_grants GROUP BY status ORDER BY status",
                )
            )
        except sqlite3.Error:
            return None
        finally:
            if connection is not None:
                connection.close()

    def _quiet_due(self) -> bool:
        since = self._quiet_since
        return since is None or (self.now() - since).total_seconds() >= IDLE_SWEEP_RECHECK_SECONDS

    def _free_idle_releases(self) -> None:
        """Reconcile sweep: free releases still held by idle campaigns (every tick, bounded).

        Covers campaigns that went idle before releases were freed at the transition, and a
        blocked campaign whose last live attempt has since settled; also records the provider
        slots such campaigns no longer hold (ADR 0153)."""
        try:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                after = self._idle_cursor
                held, held_next = idle_holders(connection, after=after)
                slots, slots_next = idle_slot_holders(connection, after=after)
                # Both lists are id-ordered windows after the cursor. Visit ids up to the
                # nearer end of a full window (the rest come next pass); wrap around once
                # both windows come up short.
                ends = [end for end in (held_next, slots_next) if end is not None]
                cursor = min(ends) if ends else None
                holders = {*held, *slots}
                for campaign_id in sorted(holders):
                    if cursor is not None and campaign_id > cursor:
                        break
                    self._free_campaign_releases(connection, campaign_id, "reconcile_sweep")
        except sqlite3.OperationalError as error:
            if not _is_busy(error):
                raise
            self._sweep_busy = True
            return
        self._idle_cursor = cursor

    def _free_campaign_releases(
        self, connection: sqlite3.Connection, campaign_id: str, trigger: str
    ) -> None:
        """Free, in the caller's transaction, the releases an idle campaign no longer needs,
        and record the provider slots its unrequested attempts stop holding (ADR 0153)."""
        for item in record_freed_slots(
            connection, campaign_id, trigger=trigger, record_event=self.store.record_runner_event
        ):
            self._actions.append(f"slot_freed:{item['attempt_id']}")
        freed = free_idle_campaign_releases(
            connection,
            campaign_id,
            trigger=trigger,
            now=_iso(self.now()),
            record_event=self.store.record_runner_event,
        )
        for item in freed:
            self._actions.append(f"release_freed:{item['release_id']}")

    def _schedule(self) -> int:
        """Start standing-approval campaigns that are due (ADR 0042); returns the count."""
        if not self.scheduler:
            return 0
        from .campaign_standing import run_scheduler

        try:
            return run_scheduler(self)
        except _LeaseLost:
            self._actions.append("lease_lost")
        except sqlite3.OperationalError as error:
            if not _is_busy(error):
                raise
        return 0

    def _lease(self, connection: sqlite3.Connection) -> bool:
        now = self.now()
        expires = _iso(now + timedelta(seconds=self.lease_seconds))
        row = connection.execute(
            "SELECT holder_id, expires_at FROM campaign_runner_lease WHERE singleton=1"
        ).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO campaign_runner_lease (singleton, holder_id, expires_at) "
                "VALUES (1, ?, ?)",
                (self.holder_id, expires),
            )
            return True
        if row["holder_id"] == self.holder_id or _parse_utc(row["expires_at"]) <= now:
            connection.execute(
                "UPDATE campaign_runner_lease SET holder_id=?, expires_at=? WHERE singleton=1",
                (self.holder_id, expires),
            )
            return True
        return False

    def _renew_lease(self) -> None:
        """CAS the runner lease before a step; a lost lease aborts the tick."""
        now = self.now()
        with self.store.runner_connection() as connection:
            row = connection.execute(
                "SELECT holder_id, expires_at FROM campaign_runner_lease WHERE singleton=1"
            ).fetchone()
            if row is None or row["holder_id"] != self.holder_id:
                raise _LeaseLost
            claimed = connection.execute(
                """UPDATE campaign_runner_lease SET expires_at=?
                WHERE singleton=1 AND holder_id=? AND expires_at=?""",
                (
                    _iso(now + timedelta(seconds=self.lease_seconds)),
                    self.holder_id,
                    row["expires_at"],
                ),
            )
            if claimed.rowcount != 1:
                raise _LeaseLost

    # -- loading --------------------------------------------------------------------

    def _load(self, campaign_id: str) -> _Ctx | None:
        with self.store.runner_connection() as connection:
            row = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
            if row is None:
                return None
            campaign = dict(row)
            approval = connection.execute(
                "SELECT * FROM campaign_approvals WHERE campaign_id=? AND status='active'",
                (campaign_id,),
            ).fetchone()
            count = connection.execute(
                "SELECT count(*) FROM campaign_approvals WHERE campaign_id=?", (campaign_id,)
            ).fetchone()[0]
        verdict = verify_stored_spec(campaign["spec_json"], campaign["spec_digest"])
        if verdict.spec is None:
            assert verdict.reason is not None
            self._block_stored_spec(campaign["id"], verdict.reason, verdict.detail)
            return None
        if getattr(verdict.spec, "module_id", None) is not None:
            # ADR 0192: a pinned module must still be live and unchanged while the campaign
            # runs; a disabled or upgraded module fails it with the module code.
            try:
                check_spec_module(verdict.spec)
            except ModulePinRefused as error:
                self._finish(campaign, "failed", reason=error.code)
                return None
        return _Ctx(
            campaign, verdict.spec, None if approval is None else dict(approval), max(count - 1, 0)
        )

    def _block_stored_spec(self, campaign_id: str, reason: str, detail: dict[str, Any]) -> None:
        """Fail closed on a stored spec the current code cannot verify, without failing it.

        A running or stopping campaign blocks through the ordinary block path (reduce-only:
        no stage or attempt row changes; attempts, grants and holds stay for a person) with
        one ``campaign.blocked`` event. A campaign in another live status (already blocked,
        cancelling, paused) keeps its status and gets one ``STORED_SPEC_EVENT``. Later passes
        find either and write nothing. Once the spec verifies again (a fix or a rollback of
        the code) ``_drive_blocked`` resumes it and clears this stop reason."""
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            row = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
            if row is None or row["status"] in TERMINAL_CAMPAIGN:
                return
            campaign = dict(row)
            blocked = connection.execute(
                """UPDATE campaigns SET status='blocked',
                stop_reason=COALESCE(stop_reason, ?), updated_at=?
                WHERE id=? AND status IN ('running','stopping')""",
                (reason, _iso(self.now()), campaign_id),
            ).rowcount
            if blocked:
                self.store.record_runner_event(
                    connection, campaign, "campaign.blocked", {"reason": reason, **detail}
                )
                self._record_stop_origin(connection, campaign)
                self._free_campaign_releases(connection, campaign_id, "campaign_blocked")
            elif not (campaign["status"] == "blocked" and campaign["stop_reason"] == reason):
                # Not this block's own later passes: those wrote their one event already.
                ctx = _Ctx(campaign, None, None, 0)  # type: ignore[arg-type]
                self._emit_once_in(
                    connection,
                    ctx,
                    STORED_SPEC_EVENT,
                    {"reason": reason, "status": campaign["status"]},
                    detail,
                )
        if blocked:
            log.error("campaign %s blocked: %s", campaign_id, reason)
            self._actions.append(f"blocked:{campaign_id}:{reason}")

    # Pure lookups read a snapshot without the write lock (v0.149.0): every caller passes a
    # SELECT and none runs inside an open runner_connection(); ``query_only`` makes a hidden
    # write fail loudly. A value read here that decides a write is re-checked by that write.
    def _campaign(self, campaign_id: str) -> dict[str, Any]:
        with self.store.runner_read() as connection:
            return dict(
                connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
            )

    def _rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.store.runner_read() as connection:
            return [dict(row) for row in connection.execute(sql, params)]

    def _one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _stage_row(self, ctx: _Ctx, key: str) -> dict[str, Any]:
        row = self._one(
            "SELECT * FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
            (ctx.campaign["id"], key),
        )
        assert row is not None
        return row

    def _attempts(self, ctx: _Ctx, key: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
            "ORDER BY attempt",
            (ctx.campaign["id"], key),
        )

    def _attempt(self, attempt_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,))
        assert row is not None
        return row

    # -- driving one campaign -------------------------------------------------------

    def _drive(self, campaign_id: str) -> None:
        ctx = self._load(campaign_id)
        if ctx is None:
            return
        if ctx.campaign["status"] in STUCK_CAMPAIGN:
            # Reduce-only (ADR 0153): an expired grant no worker ever claimed cannot run, so a
            # stuck campaign stops holding its project slot; it needs no live approval.
            self._reclaim_unclaimed_grants(ctx)
        if self._unleased_release(ctx) is not None:
            self._release_unleased_grants(ctx)
        if ctx.approval is None:
            return
        status = ctx.campaign["status"]
        if status in STUCK_CAMPAIGN:
            # ADR 0153: the evidence paths only (observation, confirmed exit, not started).
            self._reconcile_stuck(ctx)
        else:
            # Reduce-only and evidence-based (ADR 0053).
            self._resolve_exited_attempts(ctx)
        self._close_unreported_exits(ctx)  # ADR 0158: after ADR 0053, which always wins
        if status == "paused_delegation_lapsed":
            return
        now = self.now()
        if status in {"running", "stopping"}:
            with self.store.runner_connection() as connection:
                live = approver_is_live(connection, ctx.approval)
            if not live or now >= _parse_utc(ctx.approval["expires_at"]):
                self._pause(ctx, "approver_not_live" if not live else "approval_expired")
                return
        # The not_before hold (G-06): approval expiry above still bounds the wait; nothing starts.
        if campaign_hold.waiting(ctx.campaign["spec_json"], status, now) is not None:
            self._actions.append(f"waiting:{campaign_id}:{campaign_hold.REASON}")
            return
        try:
            if status in {"running", "stopping", "blocked", "cancel_requested"}:
                self._repair_stranded_stages(ctx)
            if status == "cancel_requested":
                self._drive_cancel(ctx)
            elif status == "blocked":
                self._drive_blocked(ctx)
            else:
                self._drive_running(ctx)
        except DelegationLapsed:
            if status in {"running", "stopping"}:
                self._pause(ctx, "approver_not_live")

    def _repair_stranded_stages(self, ctx: _Ctx) -> None:
        """A stage never stays ``blocked_unknown`` once none of its attempts is live or unknown.

        ``blocked_unknown`` means "an attempt's outcome is unknown" (or a held decision about it).
        It is final for ``_advance_stage``, so a stage left there after its attempt ended (the
        ADR 0169 hold on a terminal attempt, or any path that settled the attempt without moving
        the stage) was never advanced again. Each such stage follows its latest attempt, in one
        transaction with one event: ``failed_permanent`` makes the stage ``failed`` (the
        stage-failure stop applies, dependants are skipped, a ``failed_stages`` rerun picks it
        up); ``refused_budget`` makes it ``refused_budget`` and ``cancelled`` makes it ``skipped``
        (both are final for ``_advance_stage``, so ``preparing`` would strand it again); any
        other ended attempt hands the stage back to ``_advance_stage`` (``preparing``), which
        retries or finishes it by its own rules. Runs for a cancel-requested campaign too (it
        only moves a stage toward a final state, so the cancel can finish). A stage with an
        ``unknown`` or live attempt, with no attempt, or whose latest ended attempt is not
        settled yet is left alone. Idempotent; a lost lease aborts the transaction."""
        stranded = self._rows(
            "SELECT stage_key FROM campaign_stages "
            "WHERE campaign_id=? AND status='blocked_unknown'",
            (ctx.campaign["id"],),
        )
        for entry in stranded:
            key = entry["stage_key"]
            attempts = self._attempts(ctx, key)
            if not attempts or any(
                a["status"] == "unknown" or a["status"] in ACTIVE_ATTEMPT for a in attempts
            ):
                continue
            latest = attempts[-1]
            if latest["settled_cents"] is None and latest["status"] not in {
                "cancelled",
                "refused_budget",
            }:
                continue  # the settlement path has not finished: nothing to follow yet
            permanent = latest["status"] == "failed_permanent"
            target = _REPAIR_TARGET.get(latest["status"], "preparing")
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                held = connection.execute(
                    "SELECT 1 FROM campaign_stages WHERE campaign_id=? AND stage_key=? "
                    "AND status='blocked_unknown'",
                    (ctx.campaign["id"], key),
                ).fetchone()
                if held is None:
                    continue
                self._touch(
                    connection,
                    "campaign_stages",
                    "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                    (ctx.campaign["id"], key),
                    status=target,
                )
                if permanent:
                    self._record_stage_failure(connection, ctx, key, str(latest["failure_class"]))
                self.store.record_runner_event(
                    connection,
                    ctx.campaign,
                    "campaign.stage_status_repaired",
                    {
                        "stage_key": key,
                        "attempt": latest["attempt"],
                        "attempt_id": latest["id"],
                        "attempt_status": latest["status"],
                        "failure_class": latest["failure_class"],
                        "from_status": "blocked_unknown",
                        "to_status": target,
                    },
                )
            self._actions.append(f"stage_repaired:{key}")

    def _unleased_release(self, ctx: _Ctx) -> tuple[str, str] | None:
        """``(reason, detail)`` when the campaign gives back grants no worker took: paused
        (delegation lapsed, or an agent's or person's pause; ADR 0061, ADR 0167) or blocked
        (ADR 0208 addendum). The shared condition is ``unleased_release_reason``."""
        status = ctx.campaign["status"]
        steering = None
        if status == "running":
            steering = self._one(
                "SELECT paused FROM campaign_steering WHERE campaign_id=?", (ctx.campaign["id"],)
            )
        return unleased_release_reason(status, bool(steering and steering["paused"]))

    def _release_unleased_grants(self, ctx: _Ctx) -> None:
        """A paused or blocked campaign gives back each grant no worker ever took (ADR 0167;
        blocked: ADR 0208 addendum).

        Reduce-only and fail closed. A grant with any lease, operation, a recorded attempt
        operation or ``cancel_requested`` status is kept, as is any grant of a holdout stage
        or of a provider that is not a registered worker-grant or Salad route provider (a
        Salad attempt must still be ``awaiting_lease``). The release is the shared reconcile
        accounting (hold moved to settled at zero); the attempt ends
        ``failed_transient``/``not_started``, so it uses an attempt number but no scientific
        retry (ADR 0046). Resuming or unblocking places a new attempt through the normal
        admission path."""
        with self.store.runner_connection() as connection:
            candidates = unclaimed_candidates(connection, ctx.campaign["id"])
        for attempt_id in candidates:
            attempt = self._attempt(attempt_id)
            try:
                spec_stage = self._spec_stage(ctx, attempt["stage_key"])
                provider = (
                    stage_provider(attempt["provider_id"])
                    if attempt.get("provider_id")
                    else self._provider(spec_stage)
                )
                kind = provider.descriptor.kind
            except KeyError:
                continue  # unregistered provider: fail closed, the grant stays
            if kind not in UNLEASED_RELEASE_KINDS or spec_stage.holdout is not None:
                continue
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                campaign = connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                ).fetchone()
                steering = connection.execute(
                    "SELECT paused FROM campaign_steering WHERE campaign_id=?",
                    (campaign["id"],),
                ).fetchone()
                found = unleased_release_reason(
                    campaign["status"], bool(steering and steering["paused"])
                )
                if found is None:
                    return
                reason, detail = found
                grant = releasable_unleased_grant(connection, attempt_id)
                if grant is None:
                    continue
                now = _iso(self.now())
                actor = self._actor_principal(connection, campaign["id"])
                if (
                    reconcile_grant_row(
                        connection, grant, settlement_cents=0, principal_id=actor, now=now
                    )
                    is None
                ):
                    continue  # the reservation ledger cannot cover it: a person reconciles
                mark = getattr(provider, "mark_unclaimed", None)
                if kind == "salad_route" and callable(mark):
                    mark(connection, attempt_id, now)  # the Salad row leaves awaiting_lease
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt_id,),
                    status="failed_transient",
                    failure_class=NOT_STARTED,
                    failure_detail=detail,
                )
                self._settle(connection, attempt_id, 0, "unclaimed_zero")
                released = connection.execute(
                    "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
                ).fetchone()
                self.store.record_runner_event(
                    connection,
                    campaign,
                    f"execution.{reason}_released",
                    {
                        "grant_id": grant["id"],
                        "lease_count": 0,
                        "operation_count": 0,
                        "settlement_cents": 0,
                        "consumed_scientific_retry": False,
                        "provider_termination_inferred": False,
                        "operational_only": True,
                        "automatic": True,
                    },
                    task_id=grant["task_id"],
                )
                record_slot_freed(
                    connection,
                    campaign,
                    released,
                    reason=reason,
                    trigger=reason.replace("_unleased_grant", "_campaign_release"),
                    record_event=self.store.record_runner_event,
                    grant_id=grant["id"],
                )
            self._actions.append(f"slot_freed:{attempt_id}:{reason}")
        found = self._unleased_release(ctx)
        if found is not None and found[0] == PAUSED_UNLEASED_GRANT:
            self._free_paused_releases(ctx)  # a blocked campaign's releases follow ADR 0153

    def _free_paused_releases(self, ctx: _Ctx) -> None:
        """Give back the input releases a paused campaign no longer needs (ADR 0167).

        Same fail-closed rule as an idle campaign (``release_still_needed``): nothing is
        freed while any attempt using the release is in flight, ``unknown`` or unsettled, or a
        grant against it is unresolved. Idempotent: a revoked release is never active."""
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            row = connection.execute(
                "SELECT status FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            steering = connection.execute(
                "SELECT paused FROM campaign_steering WHERE campaign_id=?", (ctx.campaign["id"],)
            ).fetchone()
            if row["status"] == "running" and not (steering and steering["paused"]):
                return
            freed = free_idle_campaign_releases(
                connection,
                ctx.campaign["id"],
                trigger="paused_campaign_release",
                now=_iso(self.now()),
                record_event=self.store.record_runner_event,
                steering_paused=True,
            )
        for item in freed:
            self._actions.append(f"release_freed:{item['release_id']}")

    def _reclaim_unclaimed_grants(self, ctx: _Ctx) -> None:
        """Reconcile at zero each expired grant of a stuck campaign that no worker claimed.

        The same evidence and accounting as the expired-unattempted reconcile route and the
        running campaign's own ``reconcile_unattempted`` step: the attempt ends
        ``failed_transient``/``t1_grant_expired_unleased`` settled at zero, the grant is
        reconciled (its hold moves to settled at zero) and the project slot it held is free.
        A grant that was leased, or has an operation, is left for the evidence path."""
        with self.store.runner_connection() as connection:
            candidates = unclaimed_candidates(connection, ctx.campaign["id"])
        for attempt_id in candidates:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                campaign = connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                ).fetchone()
                if campaign["status"] not in STUCK_CAMPAIGN:
                    return
                grant = unclaimed_expired_grant(connection, attempt_id, self.now())
                if grant is None:
                    continue
                now = _iso(self.now())
                actor = self._actor_principal(connection, campaign["id"])
                if (
                    reconcile_grant_row(
                        connection, grant, settlement_cents=0, principal_id=actor, now=now
                    )
                    is None
                ):
                    continue  # the reservation ledger cannot cover it: a person reconciles
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt_id,),
                    status="failed_transient",
                    failure_class="t1_grant_expired_unleased",
                    failure_detail="grant expired unclaimed while the campaign was not running",
                )
                self._settle(connection, attempt_id, 0, "unclaimed_zero")
                attempt = connection.execute(
                    "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
                ).fetchone()
                self.store.record_runner_event(
                    connection,
                    campaign,
                    "execution.expired_unattempted_grant_reconciled",
                    {
                        "grant_id": grant["id"],
                        "expired_authority": True,
                        "lease_count": 0,
                        "operation_count": 0,
                        "settlement_cents": 0,
                        "provider_termination_inferred": False,
                        "operational_only": True,
                        "automatic": True,
                    },
                    task_id=grant["task_id"],
                )
                record_slot_freed(
                    connection,
                    campaign,
                    attempt,
                    reason=EXPIRED_UNCLAIMED_GRANT,
                    trigger="stuck_campaign_reconcile",
                    record_event=self.store.record_runner_event,
                    grant_id=grant["id"],
                )
            self._actions.append(f"slot_freed:{attempt_id}:{EXPIRED_UNCLAIMED_GRANT}")

    def _reconcile_stuck(self, ctx: _Ctx) -> None:
        """Drive a stuck campaign's attempts through the evidence paths only (ADR 0153).

        An expired leased grant is classified as the running flow's observation would; a
        confirmed exit (ADR 0053) and not-started evidence (ADR 0046) then settle it with their
        own accounting. Whatever no evidence settles keeps its slot and is reported once per
        spell. Nothing is started, cancelled or re-run and no lease is issued."""
        self._observe_stuck_leased(ctx)
        self._resolve_exited_attempts(ctx)
        if ctx.campaign["status"] == "blocked":
            # v0.104.0: evidence of spend already made still reaches the attempt while blocked
            # (reduce-only steps only; a paused campaign admits none, so it waits for resume).
            self._evidence_pass(ctx)
        for attempt in self._rows(
            """SELECT * FROM campaign_stage_attempts WHERE campaign_id=?
            AND status='unknown' ORDER BY stage_key, attempt""",
            (ctx.campaign["id"],),
        ):
            self._auto_reconcile(ctx, attempt["stage_key"], attempt)
        self._hold_stuck_leased(ctx)

    def _observe_stuck_leased(self, ctx: _Ctx) -> None:
        """Classify each expired leased worker-grant attempt of a stuck campaign as
        ``_do_observe`` would on an expired grant; a live grant is never touched."""
        with self.store.runner_connection() as connection:
            pairs = expired_leased(connection, ctx.campaign["id"], self.now(), OBSERVED)
        for attempt, _grant in pairs:
            attempt = dict(attempt)
            try:
                kind = self._provider(self._spec_stage(ctx, attempt["stage_key"])).descriptor.kind
            except KeyError:
                continue  # an unregistered provider: fail closed, the slot stays held
            if kind != "worker_grant":
                continue  # a route provider settles through its own guardian
            seen = self._observe(attempt)
            verdict = self._expired_observation(ctx, attempt, seen)
            if verdict is None:
                continue
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                campaign = connection.execute(
                    "SELECT status FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                ).fetchone()
                if campaign["status"] not in STUCK_CAMPAIGN:
                    return
                current = connection.execute(
                    "SELECT revision FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
                ).fetchone()
                # Nothing else can write while this transaction holds the lock, so an
                # unchanged observation and attempt mean the verdict still holds.
                if (
                    current["revision"] != attempt["revision"]
                    or self._observe_in(connection, attempt) != seen
                ):
                    continue
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=? AND revision=?",
                    (attempt["id"], attempt["revision"]),
                    status="unknown",
                    failure_class=verdict[0],
                    failure_detail=verdict[1],
                    **({"operation_id": seen["operation_id"]} if seen["operation_id"] else {}),
                )
            self._actions.append(f"stuck_observed:{attempt['id']}:{verdict[0]}")

    def _expired_observation(
        self, ctx: _Ctx, attempt: dict[str, Any], seen: dict[str, Any]
    ) -> tuple[str, str] | None:
        """``_do_observe``'s classification of an attempt whose leased grant has expired:
        (failure_class, detail) when it would go ``unknown``, else None (keep waiting)."""
        if seen["grant"]["status"] not in ("active", "cancel_requested"):
            return None
        if seen["operation_id"] is None:
            if seen["leases"]:
                return "observed_unknown", "leased grant expired without an operation"
            return None
        reconciliation = seen["reconciliation"]
        state = reconciliation["observed_state"] if reconciliation else "unknown"
        confirmed = bool(reconciliation and reconciliation["termination_confirmed"])
        if state == "running":
            return None
        if state != "exited" or not confirmed:
            return "observed_unknown", f"observed {state}, termination confirmed={confirmed}"
        receipt, manifest = seen["receipt"], seen["manifest"]
        if (receipt is None or (manifest is None and receipt["exit_code"] == 0)) and (
            self._outputs_arriving(ctx, attempt, seen)
        ):
            return None  # outputs still uploading (ADR 0064)
        if receipt is None:
            return "missing_receipt", "exited without a run receipt before grant expiry"
        if manifest is None and receipt["exit_code"] == 0:
            return "missing_manifest", "successful exit without a quarantined output manifest"
        return None  # a complete run: the normal flow collects it on resume

    def _hold_stuck_leased(self, ctx: _Ctx) -> None:
        """One ``campaign.slot_held`` per expired leased grant no evidence settled, per spell."""
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            if campaign["status"] not in STUCK_CAMPAIGN:
                return
            now = self.now()
            for attempt, grant in expired_leased(
                connection, campaign["id"], now, HELD, unheld=True
            ):
                item = record_slot_held(
                    connection,
                    campaign,
                    attempt,
                    grant,
                    held_evidence(connection, grant, now),
                    record_event=self.store.record_runner_event,
                )
                self._actions.append(f"slot_held:{attempt['id']}:{item['reason']}")

    def _pause(self, ctx: _Ctx, reason: str) -> None:
        with self.store.runner_connection() as connection:
            updated = connection.execute(
                """UPDATE campaigns SET status='paused_delegation_lapsed', updated_at=?
                WHERE id=? AND status IN ('running','stopping')""",
                (_iso(self.now()), ctx.campaign["id"]),
            )
            if updated.rowcount:
                self.store.record_runner_event(
                    connection, ctx.campaign, "campaign.delegation_lapsed", {"reason": reason}
                )
                self._free_campaign_releases(connection, ctx.campaign["id"], "campaign_paused")
        self._actions.append(f"paused:{ctx.campaign['id']}:{reason}")

    # -- step plumbing --------------------------------------------------------------

    def _step(
        self,
        ctx: _Ctx,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        ordinal: int,
        build: Callable[[], tuple[dict[str, str], dict[str, Any]]],
        route_policy: TargetPolicy | None = None,
        hold: Callable[[], bool] | None = None,
    ) -> StepResult:
        assert ctx.approval is not None
        self._renew_lease()
        if (
            step not in REDUCE_ONLY_STEPS
            and ctx.campaign["status"] in FORWARD_LEGAL_STATUSES
            and not self._still_forward_legal(ctx)
        ):
            # The campaign left running/stopping earlier in this pass: no forward step is
            # attempted, nothing is written, and the pass for this campaign ends (the tick
            # defers it). The attempt keeps its reservation and hold (ADR 0038 addendum).
            raise StepTransient(f"{step}: campaign no longer running")
        provider_id = None if stage_key is None else self._spec_stage(ctx, stage_key).provider
        result = self.steps.run(
            campaign=ctx.campaign,
            approval=ctx.approval,
            generation=ctx.generation,
            stage_key=stage_key,
            attempt=attempt,
            step=step,
            ordinal=ordinal,
            build=build,
            approver_is_live=approver_is_live,
            route_policy=route_policy,
            before_call=self._renew_lease,
            provider_id=provider_id,
            hold=hold,
        )
        if result.executed:
            self._budget -= 1
            self._executed = True
            self._actions.append(f"{step}:{stage_key or '-'}:{attempt or '-'}")
        return result

    def _hold_lease(self, connection: sqlite3.Connection) -> None:
        """Abort a state transition committed by a runner that no longer holds the lease."""
        row = connection.execute(
            "SELECT holder_id FROM campaign_runner_lease WHERE singleton=1"
        ).fetchone()
        if row is None or row["holder_id"] != self.holder_id:
            raise _LeaseLost

    def _touch(
        self, connection: sqlite3.Connection, table: str, where: str, params: tuple, **fields: Any
    ) -> None:
        self._hold_lease(connection)
        assignments = ", ".join(f"{name}=?" for name in fields)
        stamp = _iso(self.now())
        connection.execute(
            f"UPDATE {table} SET {assignments}{', ' if assignments else ''}revision=revision+1, "
            f"updated_at=? WHERE {where}",
            (*fields.values(), stamp, *params),
        )
        if table == "campaign_stage_attempts" and where.startswith("id=?"):
            # The attempt's frame follows its observed state in the same transaction.
            self._sync_frame(connection, params[0])
            if "status" in fields or "failure_class" in fields:
                self._record_attempt_origin(connection, params[0])

    def _record_attempt_origin(self, connection: sqlite3.Connection, attempt_id: str) -> None:
        """Record where a failed attempt's failure came from, once per failure."""
        payload = attempt_origin_payload(connection, attempt_id)
        if payload is None:
            return
        campaign = connection.execute(
            "SELECT c.* FROM campaigns c JOIN campaign_stage_attempts a ON a.campaign_id=c.id "
            "WHERE a.id=?",
            (attempt_id,),
        ).fetchone()
        self.store.record_runner_event(connection, campaign, ATTEMPT_ORIGIN_EVENT, payload)

    def _record_stop_origin(
        self, connection: sqlite3.Connection, campaign: Mapping[str, Any]
    ) -> None:
        """Record where the campaign's current stop reason came from, when it is a failure."""
        payload = stop_origin_payload(connection, campaign["id"])
        if payload is not None:
            self.store.record_runner_event(connection, campaign, STOP_ORIGIN_EVENT, payload)

    def _set_stage(self, ctx: _Ctx, key: str, **fields: Any) -> None:
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
                **fields,
            )

    def _set_attempt(self, attempt_id: str, **fields: Any) -> None:
        with self.store.runner_connection() as connection:
            self._touch(connection, "campaign_stage_attempts", "id=?", (attempt_id,), **fields)

    def _spec_stage(self, ctx: _Ctx, key: str) -> NormalStage:
        """The stage as it runs now: on the candidate it was last placed on (ADR 0060).

        A stage that names one provider (no alternates, no ADR 0058 reroute targets) always runs
        on it, unchanged, unless an earlier attempt failed there before start with nothing spent
        and the stage lists another profile (ADR 0060 addendum): it then runs on the profile its
        recorded ``campaign.salad_profile_switched`` events name (ADR 0151)."""
        base = ctx.spec.stage(key)
        if base.has_candidates:
            row = self._one(
                "SELECT provider_id FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
            )
            base = self._on_candidate(base, None if row is None else row["provider_id"])
        # ADR 0151: a Salad stage that lists alternate profiles runs on the profile its recorded
        # pre-start switches on this candidate name (without alternates: unchanged, no read).
        return salad_fallback.current_stage(self, ctx, key, base)

    @staticmethod
    def _on_candidate(base: NormalStage, provider_id: str | None) -> NormalStage:
        if not provider_id:
            return base
        try:
            return stage_on_candidate(base, provider_id)
        except KeyError:  # never placed outside the approved list; keep the stage's own
            return base

    @staticmethod
    def _provider(spec_stage: NormalStage) -> Any:
        return stage_provider(spec_stage.provider)

    @staticmethod
    def _candidate_ids(ctx: _Ctx) -> list[str]:
        """Every provider any stage of the approved spec may run on (ADR 0060)."""
        return sorted({pid for s in ctx.spec.stages for pid in s.candidate_ids})

    def _providers(self, ctx: _Ctx) -> list[Any]:
        found = []
        for pid in self._candidate_ids(ctx):
            try:
                found.append(stage_provider(pid))
            except KeyError:  # dropped since approval: its stages fail in _advance_stage
                continue
        return found

    def _dropped_provider_exposure(
        self, connection: sqlite3.Connection, ctx: _Ctx, campaign_id: str
    ) -> bool:
        """True when a provider no longer registered still has an unsettled attempt.

        Such a provider cannot be asked about its exposure, so it is treated as open
        (fail closed) until the provider is registered again."""
        for pid in self._candidate_ids(ctx):
            try:
                stage_provider(pid)
                continue
            except KeyError:
                pass
            if connection.execute(
                """SELECT 1 FROM campaign_stage_attempts a JOIN campaign_stages s
                ON s.campaign_id=a.campaign_id AND s.stage_key=a.stage_key
                WHERE a.campaign_id=? AND COALESCE(a.provider_id, s.provider_id)=?
                AND a.settled_cents IS NULL LIMIT 1""",
                (campaign_id, pid),
            ).fetchone():
                return True
        return False

    # -- the facade providers use (RunnerServices) -----------------------------------

    def connection(self):
        """The runner connection (a context manager); writes need the held lease."""
        return self.store.runner_connection()

    def rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return self._rows(sql, params)

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        return self._one(sql, params)

    def step(self, ctx, key, attempt, step, ordinal, build, route_policy=None):
        return self._step(ctx, key, attempt, step, ordinal, build, route_policy)

    def bound_inputs(self, ctx: _Ctx, key: str) -> tuple[late_bound.ResolvedStageInput, ...]:
        """The stage-output inputs bound when the stage started (ADR 0140): only resolved
        digests, sizes, classes and labels, never a reference a provider must resolve."""
        # The image the attempt runs now (the stage on its placed candidate and profile, which
        # its grant pins), never the spec stage's; unknown refuses a recorded image's resume.
        # Read before the transaction: the placed stage may read the recorded profile switches.
        spec = getattr(ctx, "spec", None)
        image = None if spec is None else self._spec_stage(ctx, key).image
        with self.store.runner_connection() as connection:
            bound = late_bound.bound_inputs(connection, ctx.campaign, key)
            # A retry of an interrupted attempt also gets that attempt's salvaged checkpoint,
            # bound by digest under its declared name; a stage with none starts clean.
            checkpoint = retry_checkpoint(connection, ctx.campaign, key, image=image)
        if checkpoint is None or any(item.name == checkpoint.name for item in bound):
            return bound
        return (*bound, checkpoint)

    def set_stage(self, ctx: _Ctx, key: str, **fields: Any) -> None:
        self._set_stage(ctx, key, **fields)

    def set_attempt(self, attempt_id: str, **fields: Any) -> None:
        self._set_attempt(attempt_id, **fields)

    def touch(
        self, connection: sqlite3.Connection, table: str, where: str, params: tuple, **fields: Any
    ) -> None:
        self._touch(connection, table, where, params, **fields)

    def hold_lease(self, connection: sqlite3.Connection) -> None:
        self._hold_lease(connection)

    def stamp(self) -> str:
        return _iso(self.now())

    @staticmethod
    def parse_utc(value: str) -> datetime:
        return _parse_utc(value)

    def campaign(self, campaign_id: str) -> dict[str, Any]:
        return self._campaign(campaign_id)

    def attempt(self, attempt_id: str) -> dict[str, Any]:
        return self._attempt(attempt_id)

    def stage_row(self, ctx: _Ctx, key: str) -> dict[str, Any]:
        return self._stage_row(ctx, key)

    def spec_stage(self, ctx: _Ctx, key: str) -> NormalStage:
        return self._spec_stage(ctx, key)

    def stage_for(self, attempt: Mapping[str, Any]) -> NormalStage:
        """The normalized spec stage an attempt row belongs to."""
        row = self._one("SELECT spec_json FROM campaigns WHERE id=?", (attempt["campaign_id"],))
        assert row is not None
        stage = normalize(parse_spec_json(row["spec_json"])).stage(attempt["stage_key"])
        # ``attempt`` may be a dict or an sqlite3.Row; both index by column name.
        return self._on_candidate(stage, attempt["provider_id"])

    def stage_failed(self, ctx: _Ctx, key: str, reason: str) -> bool:
        return self._stage_failed(ctx, key, reason)

    def record_event(
        self, connection: sqlite3.Connection, campaign: dict[str, Any], event_type: str, payload
    ) -> None:
        self.store.record_runner_event(connection, campaign, event_type, payload)

    def completed_step(
        self, connection, campaign_id: str, key: str, attempt: int, step: str, ordinal: int
    ):
        return self.steps.completed(connection, campaign_id, key, attempt, step, ordinal)

    def observe_grant_state(self, attempt: Mapping[str, Any]) -> dict[str, Any]:
        """Grant, lease, operation, reconciliation, receipt and manifest of an attempt."""
        return self._observe(dict(attempt))

    def observe_grant(self, ctx: _Ctx, stage: dict[str, Any], attempt: dict[str, Any]) -> bool:
        """Drive a worker-grant attempt from granted to exited (shared grant observation)."""
        return self._do_observe(ctx, stage, self._spec_stage(ctx, stage["stage_key"]), attempt)

    def revoke_grant(
        self, ctx: _Ctx, key: str, attempt: dict[str, Any], grant: dict[str, Any]
    ) -> None:
        self._revoke(ctx, key, attempt, grant)

    def settle_attempt(
        self, connection: sqlite3.Connection, attempt_id: str, cents: int, basis: str
    ) -> None:
        self._settle(connection, attempt_id, cents, basis)

    def emit_once(self, ctx: _Ctx, event_type: str, match: dict[str, Any], payload: dict) -> bool:
        """One event per (type, match); the runner re-derives state every tick. True when this
        call recorded it."""
        self.warm_emit_index(ctx, event_type)
        with self.store.runner_connection() as connection:
            return self._emit_once_in(connection, ctx, event_type, match, payload)

    def _emit_once_in(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        event_type: str,
        match: dict[str, Any],
        payload: dict,
    ) -> bool:
        """``emit_once`` inside a transaction the caller already holds."""
        if self.emit_seen(connection, ctx, event_type, match):
            return False
        self.store.record_runner_event(connection, ctx.campaign, event_type, {**match, **payload})
        return True

    def _index(self) -> EmitIndex:
        index = self.__dict__.get("_emit_index")
        if index is None:
            index = self.__dict__["_emit_index"] = EmitIndex(self.store.database_path)
        return index

    def warm_emit_index(self, ctx: _Ctx, event_type: str) -> None:
        """Fill a cold index entry before the writer lock is taken (best effort)."""
        try:
            self._index().warm(ctx.campaign["project_id"], event_type, ctx.campaign["id"])
        except sqlite3.Error:
            pass  # the in-transaction check falls back to the exact query

    def emit_seen(
        self, connection: sqlite3.Connection, ctx: _Ctx, event_type: str, match: dict[str, Any]
    ) -> bool:
        """Whether ``emit_once`` already wrote (event_type, match) for this campaign.

        Exact, but answered from an in-process index of committed events so the writer lock does
        not scan the whole event type (see ``EmitIndex``); a cold index costs one full read."""
        return self._index().seen(
            connection, ctx.campaign["project_id"], event_type, ctx.campaign["id"], match
        )

    def awaiting_human(
        self,
        ctx: _Ctx,
        key: str,
        record: str | list[str],
        reason: str,
        attempt: int | None = None,
    ) -> None:
        records = [record] if isinstance(record, str) else list(record)
        self.emit_once(
            ctx,
            "campaign.stage_awaiting_human",
            {"stage_key": key, "attempt": attempt, "reason": reason},
            {"records": records},
        )

    # -- ledger ---------------------------------------------------------------------

    def _settle(
        self,
        connection: sqlite3.Connection,
        attempt_id: str,
        settlement: int,
        basis: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        """Settle and close one attempt's frame exactly once (lease check, then the core).

        Fails closed when the attempt's provider is not registered: its settlement
        bookkeeping (``on_settled``) cannot run, so nothing settles, the step fails with
        ``settlement_unavailable`` and the refusal is recorded once this transaction has
        rolled back (``provider_unregistered``)."""
        self._hold_lease(connection)
        try:
            validate_amount(basis, settlement)
        except SettlementRefused as refused:
            raise StepFailed("reconcile_grant", "settlement_unavailable", str(refused)) from None
        row = self._attempt_context(connection, attempt_id)
        if row is None:
            raise NotFound(f"campaign attempt {attempt_id} not found")
        provider = self._provider_or_none(row["resolved_provider_id"])
        if provider is None:
            self._settlement_blocked[attempt_id] = row["resolved_provider_id"]
            raise StepFailed(
                "reconcile_grant",
                "settlement_unavailable",
                f"provider {row['resolved_provider_id']!r} is not registered",
            )
        # Provider bookkeeping tied to the settlement commits in the same transaction; a
        # registered provider without the hook has none.
        hook = getattr(provider, "on_settled", None)
        now = _iso(self.now())
        tenant = frames.Tenant(row["org_id"], row["project_id"])
        actor = frames.Actor("runner", self._actor_principal(connection, row["campaign_id"]))
        frame = self._open_frame(connection, attempt_id)
        if frame["state"] not in {"settling", "closed"}:
            frame = self._frame_terminal(connection, row, frame, tenant, actor, now)
        try:
            settle_frame(
                connection,
                frame["frame_id"],
                FrameSettlement(
                    tenant=tenant,
                    cents=settlement,
                    basis=basis,
                    # Deterministic, so a replay after a crash settles nothing a second time.
                    request_digest=canonical_digest([attempt_id, settlement, basis]),
                    now=now,
                    actor=actor,
                    # A verdict-based basis on an ambiguous billable frame is gated in
                    # settle_frame; the receipt names the provider that supplied the settlement.
                    evidence={
                        "campaign_id": row["campaign_id"],
                        "stage_key": row["stage_key"],
                        "settlement_source": row["resolved_provider_id"],
                        **(evidence or {}),
                    },
                    on_settled=hook,
                ),
            )
        except SettlementRefused as refused:
            raise StepFailed("reconcile_grant", "settlement_unavailable", str(refused)) from None

    # -- execution frames (ADR 0041) -------------------------------------------------

    @staticmethod
    def _attempt_context(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
        return connection.execute(
            """SELECT a.*, COALESCE(a.provider_id, s.provider_id) AS resolved_provider_id,
            c.org_id, c.project_id, c.spec_digest, c.status AS campaign_status
            FROM campaign_stage_attempts a
            JOIN campaign_stages s ON s.campaign_id=a.campaign_id AND s.stage_key=a.stage_key
            JOIN campaigns c ON c.id=a.campaign_id WHERE a.id=?""",
            (attempt_id,),
        ).fetchone()

    @staticmethod
    def _actor_principal(connection: sqlite3.Connection, campaign_id: str) -> str:
        """Frame events are attributed like runner events: the approver, else the submitter."""
        actor = campaign_actor(connection, campaign_id)
        assert actor is not None
        return actor

    def _open_frame(self, connection: sqlite3.Connection, attempt_id: str) -> dict[str, Any]:
        """The attempt's stage frame, opened through ``reserved`` if it has none yet.

        A reservation opens it in the hold's own transaction; an attempt reserved before
        frames existed gets one when it is next settled."""
        row = self._attempt_context(connection, attempt_id)
        assert row is not None
        tenant = frames.Tenant(row["org_id"], row["project_id"])
        existing = frames.frame_for_attempt(connection, attempt_id, tenant)
        if existing is not None:
            return existing
        actor = frames.Actor("runner", self._actor_principal(connection, row["campaign_id"]))
        now = _iso(self.now())
        frame_id = frames.stage_frame_id(
            frames.campaign_frame_id(row["campaign_id"]), row["stage_key"], row["attempt"]
        )
        frame = frames.open_frame(
            connection,
            frame_id=frame_id,
            tenant=tenant,
            kind="stage",
            provider_id=row["resolved_provider_id"] or "unassigned",
            idempotency_key="tessera-frame-" + frame_id[:32],
            hold_cents=row["hold_cents"],
            actor=actor,
            now=now,
            parent_frame_id=frames.campaign_frame_id(row["campaign_id"]),
            campaign_attempt_id=attempt_id,
        )
        # The approved spec pins the stage's shape; its admission checks ran at approval.
        frame = frames.transition(
            connection,
            frame_id,
            tenant,
            to_state="validated",
            expected_revision=frame["revision"],
            trigger="approved_spec",
            actor=actor,
            now=now,
            fields={"shape_digest": canonical_digest([row["spec_digest"], row["stage_key"]])},
        )
        return frames.transition(
            connection,
            frame_id,
            tenant,
            to_state="reserved",
            expected_revision=frame["revision"],
            trigger="campaign_hold",
            actor=actor,
            now=now,
            evidence_digest=canonical_digest([attempt_id, row["hold_cents"]]),
        )

    @staticmethod
    def _outcome_evidence(row: Mapping[str, Any]) -> str:
        return canonical_digest(
            {
                name: row[name]
                for name in (
                    "id",
                    "status",
                    "grant_id",
                    "operation_id",
                    "run_receipt_digest",
                    "exit_code",
                    "manifest_digest",
                    "failure_class",
                )
            }
        )

    @staticmethod
    def _bindings(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "grant_id": row["grant_id"],
            "operation_id": row["operation_id"],
            "admitted_attempt_id": row["admitted_attempt_id"],
        }

    def _sync_frame(self, connection: sqlite3.Connection, attempt_id: str) -> None:
        """Move the frame forward to what the attempt row shows; never past a terminal.

        A grant is the create intent (``creating``); an operation is the provider handle
        (``running``); a confirmed exit with a run receipt is the terminal outcome. An
        unknown observation flags the frame ambiguous. Anything else waits for settlement."""
        row = self._attempt_context(connection, attempt_id)
        if row is None:
            return
        tenant = frames.Tenant(row["org_id"], row["project_id"])
        frame = frames.frame_for_attempt(connection, attempt_id, tenant)
        if frame is None or frame["state"] in {"settling", "closed"}:
            return
        actor = frames.Actor("runner", self._actor_principal(connection, row["campaign_id"]))
        now = _iso(self.now())
        bindings = self._bindings(row)
        if frame["state"] == "reserved" and row["grant_id"] is not None:
            frame = frames.transition(
                connection,
                frame["frame_id"],
                tenant,
                to_state="creating",
                expected_revision=frame["revision"],
                trigger="grant_issued",
                actor=actor,
                now=now,
                evidence_digest=canonical_digest([row["grant_id"]]),
                fields={**bindings, "create_intent_id": row["grant_id"]},
            )
        if frame["state"] == "creating" and row["operation_id"] is not None:
            frame = frames.transition(
                connection,
                frame["frame_id"],
                tenant,
                to_state="running",
                expected_revision=frame["revision"],
                trigger="operation_bound",
                actor=actor,
                now=now,
                evidence_digest=canonical_digest([row["operation_id"]]),
                fields={**bindings, "provider_handle": row["operation_id"]},
            )
        if (
            frame["state"] == "running"
            and row["status"] == "exited"
            and row["exit_code"] is not None
            and row["run_receipt_digest"] is not None
        ):
            outcome = "succeeded" if row["exit_code"] == 0 else "failed"
            evidence = self._outcome_evidence(row)
            frame = frames.transition(
                connection,
                frame["frame_id"],
                tenant,
                to_state=outcome,
                expected_revision=frame["revision"],
                trigger="exit_confirmed",
                actor=actor,
                now=now,
                evidence_digest=evidence,
                fields={**bindings, "outcome": outcome, "outcome_evidence_digest": evidence},
            )
        if row["status"] == "unknown" and frame["state"] in frames.AMBIGUOUS_STATES:
            frames.flag_ambiguous(
                connection,
                frame["frame_id"],
                tenant,
                reason="observed_unknown",
                expected_revision=frame["revision"],
                actor=actor,
                now=now,
                evidence_digest=self._outcome_evidence(row),
            )

    def _frame_terminal(
        self,
        connection: sqlite3.Connection,
        row: Mapping[str, Any],
        frame: dict[str, Any],
        tenant: frames.Tenant,
        actor: frames.Actor,
        now: str,
    ) -> dict[str, Any]:
        """Bring a frame to its terminal outcome at settlement time.

        The outcome comes from the attempt as settled: no grant ever issued is ``cancelled``
        before any create intent; a grant that never bound an operation is ``lost`` (the
        reconcile that settles it is the absence proof); a run with a confirmed zero exit
        is ``succeeded``; a cancel is ``cancelled``; a nonzero exit is ``failed``; a run with no
        observed exit is ``lost``."""
        self._sync_frame(connection, row["id"])
        frame = frames.get_frame(connection, frame["frame_id"], tenant)
        if frame["state"] in frames.TERMINAL_STATES:
            return frame
        ran = row["operation_id"] is not None or frame["state"] == "running"
        if row["failure_class"] == NOT_STARTED and frame["state"] in frames.AMBIGUOUS_STATES:
            # ADR 0046: control-plane records show nothing ever started, so the frame is
            # closed as lost (no outcome is claimed) and settles zero with that evidence.
            outcome = "lost"
        elif row["grant_id"] is None and frame["state"] in {"requested", "validated", "reserved"}:
            outcome = "cancelled"
        elif not ran:
            outcome = "lost"
        elif (
            row["exit_code"] == 0
            and row["run_receipt_digest"] is not None
            and row["status"]
            not in {"failed_transient", "failed_permanent", "unknown", "cancelled"}
        ):
            outcome = "succeeded"
        elif row["exit_code"] is not None and row["exit_code"] != 0:
            outcome = "failed"
        elif row["status"] == "cancelled" or row["campaign_status"] == "cancel_requested":
            outcome = "cancelled"
        elif row["exit_code"] is None:
            # No exit was observed (an unknown attempt a human reconciled): never claim a
            # failure nobody saw. ``lost`` keeps the ambiguity until the frame closes.
            outcome = "lost"
        else:
            outcome = "failed"
        evidence = self._outcome_evidence(row)
        fields = {**self._bindings(row), "outcome": outcome, "outcome_evidence_digest": evidence}
        if row["grant_id"] is not None:
            fields["create_intent_id"] = row["grant_id"]
        if row["operation_id"] is not None:
            fields["provider_handle"] = row["operation_id"]
        return frames.drive_to(
            connection,
            frame["frame_id"],
            tenant,
            outcome,
            trigger="settlement_outcome",
            actor=actor,
            now=now,
            evidence_digest=evidence,
            fields=fields,
        )

    def _record_blocked_settlements(self) -> None:
        """Record each settlement refused for an unregistered provider, once per attempt:
        a ``campaign.settlement_unavailable`` event and the frame's ``provider_unregistered``
        ambiguity flag, in a transaction of their own."""
        pending, self._settlement_blocked = self._settlement_blocked, {}
        for attempt_id, provider_id in sorted(pending.items(), key=lambda item: item[0]):
            try:
                with self.store.runner_connection() as connection:
                    self._hold_lease(connection)
                    row = self._attempt_context(connection, attempt_id)
                    if row is None or row["settled_cents"] is not None:
                        continue
                    frame = self._open_frame(connection, attempt_id)
                    if frame["ambiguous_reason"] == frames.PROVIDER_UNREGISTERED:
                        continue  # already recorded
                    actor = frames.Actor(
                        "runner", self._actor_principal(connection, row["campaign_id"])
                    )
                    frames.flag_ambiguous(
                        connection,
                        frame["frame_id"],
                        frames.Tenant(row["org_id"], row["project_id"]),
                        reason=frames.PROVIDER_UNREGISTERED,
                        expected_revision=frame["revision"],
                        actor=actor,
                        now=_iso(self.now()),
                    )
                    campaign = dict(
                        connection.execute(
                            "SELECT * FROM campaigns WHERE id=?", (row["campaign_id"],)
                        ).fetchone()
                    )
                    self.store.record_runner_event(
                        connection,
                        campaign,
                        "campaign.settlement_unavailable",
                        {
                            "stage_key": row["stage_key"],
                            "attempt": row["attempt"],
                            "attempt_id": attempt_id,
                            "provider_id": provider_id,
                            "frame_id": frame["frame_id"],
                            "reason": frames.PROVIDER_UNREGISTERED,
                        },
                    )
                self._actions.append(f"settlement_unavailable:{attempt_id}")
            except _LeaseLost:
                return

    @staticmethod
    def _provider_or_none(provider_id: str | None) -> Any:
        try:
            return None if provider_id is None else stage_provider(provider_id)
        except KeyError:
            return None

    def _settlement_for(self, stage: NormalStage, attempt: Mapping[str, Any]) -> tuple[int, str]:
        """``(cents, basis)`` to settle a reconciled attempt, from its provider.

        A provider with no settlement source refuses rather than erase a real cost; a basis
        outside the closed core enum is a runner error that blocks the attempt, never stored.
        """
        provider = self._provider_or_none(stage.provider)
        if provider is None:
            raise StepFailed(
                "reconcile_grant",
                "settlement_unavailable",
                f"no settlement source for provider {stage.provider}",
            )
        settlement = provider.settle(self, dict(attempt))  # may raise Waiting
        if settlement.basis not in _BASES:
            self._block_unknown_basis(attempt)
            raise _Waiting
        return settlement.cents, settlement.basis

    def block_settlement_mismatch(
        self,
        attempt: Mapping[str, Any],
        within: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        """A replayed settlement differs from the current one: the attempt is unknown, nothing
        is settled and the campaign blocks, all in one transaction. ``within`` adds a provider's
        own row writes to that transaction."""
        detail = "recorded settlement differs from the current settlement"
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="unknown",
                failure_class="observed_unknown",
                failure_detail=detail,
            )
            if within is not None:
                within(connection)
            campaign = dict(
                connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (attempt["campaign_id"],)
                ).fetchone()
            )
            blocked = connection.execute(
                """UPDATE campaigns SET status='blocked', stop_reason=COALESCE(stop_reason,
                'settlement_mismatch'), updated_at=? WHERE id=? AND status='running'""",
                (_iso(self.now()), attempt["campaign_id"]),
            ).rowcount
            if blocked:
                self.store.record_runner_event(
                    connection, campaign, "campaign.blocked", {"reason": "settlement_mismatch"}
                )
                self._record_stop_origin(connection, campaign)
                self._free_campaign_releases(connection, campaign["id"], "campaign_blocked")

    def _block_unknown_basis(self, attempt: Mapping[str, Any]) -> None:
        self._set_attempt(
            attempt["id"],
            status="unknown",
            failure_class="observed_unknown",
            failure_detail="provider returned an unknown settlement basis",
        )

    # -- running campaigns ----------------------------------------------------------

    def _drive_running(self, ctx: _Ctx) -> None:
        providers = self._providers(ctx)
        for provider in providers:
            # Isolated like a stage: one provider's upkeep error never stops the stages.
            self._guard_hook(
                ctx, provider, "after_tick", lambda p=provider: p.after_tick(self, ctx)
            )
        if providers and self._campaign(ctx.campaign["id"])["status"] not in {
            "running",
            "stopping",
        }:
            return
        # Evidence first (v0.104.0): a run recorded during a block, or late-imported, is
        # verified before any stage's silent-executor clock is read.
        self._evidence_pass(ctx, providers)
        self._reserve_waiting[ctx.campaign["id"]] = set()
        self._drive_held_unknowns(ctx)
        order = self._rows(
            "SELECT stage_key FROM campaign_stages WHERE campaign_id=? ORDER BY topo_index",
            (ctx.campaign["id"],),
        )
        for entry in order:
            if self._budget <= 0:
                return
            if not self._still_forward_legal(ctx):
                # A stage of this pass blocked the campaign (an unknown attempt, a fallback
                # hold, a settlement mismatch) or a person cancelled it: the pass ends here, so
                # no later stage takes a forward step it would be refused (ADR 0038 addendum).
                self._actions.append(f"pass_ended:{ctx.campaign['id']}")
                return
            key = entry["stage_key"]
            try:
                if self._drive_stage_cancel(ctx, key):
                    continue
                self._unwind_failed(ctx, key)
                for _ in range(MAX_STAGE_LOOPS):
                    self._executed = False
                    if not self._advance_stage(ctx, key) or self._executed:
                        break
                    if not self._still_forward_legal(ctx):
                        break
            except (
                _LeaseLost,
                DelegationLapsed,
                _Waiting,
                StepTransient,
                sqlite3.OperationalError,
                faults.HostFault,
            ):
                # Control flow (lease, delegation, waiting, contention), database faults and
                # host faults end the pass exactly as before.
                raise
            except StepFailed as error:
                self._stage_step_failed(ctx, key, error)
            except OSError as error:
                kind = self._unit_os_error(error)
                if kind == faults.IO:
                    self._actions.append(f"io_deferred:{ctx.campaign['id']}:{key}")
                elif faults.is_missing_blob(error):
                    self._stage_os_failed(ctx, key, error)
                else:
                    # Any other filesystem error (unlisted errno, transient, a missing or
                    # unreadable file) is counted toward the breaker; the stage is not failed.
                    self._stage_runner_error(
                        ctx, key, type(error).__name__, errno=faults.fault_kind(error)
                    )
            except Exception as error:  # noqa: BLE001 - one stage must not starve the others
                self._stage_runner_error(ctx, key, type(error).__name__)
        self._block_if_only_held(ctx)
        self._maybe_complete(ctx)

    def _drive_held_unknowns(self, ctx: _Ctx) -> None:
        """ADR 0234: a running campaign's stage held alone on an unknown attempt gets the same
        evidence paths a blocked campaign's does (not-started evidence, a person's reconcile),
        so it is released, retried or failed without blocking the stages beside it."""
        rows = self._rows(
            """SELECT a.* FROM campaign_stage_attempts a JOIN campaign_stages s
            ON s.campaign_id = a.campaign_id AND s.stage_key = a.stage_key
            WHERE a.campaign_id=? AND a.status='unknown' AND s.status='blocked_unknown'
            ORDER BY a.stage_key, a.attempt""",
            (ctx.campaign["id"],),
        )
        for attempt in rows:
            key = attempt["stage_key"]
            if not isolation.isolates(ctx.spec, key) or not self._still_forward_legal(ctx):
                continue
            if self._auto_reconcile(ctx, key, attempt):
                continue
            if not self._still_forward_legal(ctx):
                return
            self._observe_reconciled_unknown(ctx, attempt, blocked=False)

    def _classify(self, error: BaseException) -> str:
        """``runner_faults.classify`` against this runner's state directory."""
        return faults.classify(error, self.state_dir)

    def _unit_os_error(self, error: OSError) -> str:
        """The class of a filesystem error one stage or hook raised outside a step: a host
        fault becomes ``HostFault`` (the runner pauses, nothing is counted), a brief I/O error
        feeds the tick's host I/O streak and counts nothing; any other class is returned for
        the caller to count toward the campaign's breaker."""
        kind = self._classify(error)
        if kind == faults.ENVIRONMENT:
            raise faults.HostFault(faults.fault_kind(error), type(error).__name__) from None
        if kind == faults.IO:
            self._tick_io = True
        return kind

    def _guard_hook(self, ctx: _Ctx, provider: Any, hook: str, call: Callable[[], None]) -> None:
        """Run one provider's pre-stage hook under the same per-unit guard as a stage."""
        try:
            call()
        except (
            _LeaseLost,
            DelegationLapsed,
            _Waiting,
            StepTransient,
            sqlite3.OperationalError,
            faults.HostFault,
        ):
            raise
        except StepFailed as error:
            self._hook_runner_error(
                ctx,
                provider,
                hook,
                "StepFailed",
                step=error.step,
                step_error_class=error.error_class,
            )
        except OSError as error:
            if self._unit_os_error(error) == faults.IO:
                return
            self._hook_runner_error(
                ctx, provider, hook, type(error).__name__, errno=faults.fault_kind(error)
            )
        except Exception as error:  # noqa: BLE001 - one hook must not starve the stages
            self._hook_runner_error(ctx, provider, hook, type(error).__name__)

    def _hook_runner_error(
        self, ctx: _Ctx, provider: Any, hook: str, error_class: str, **detail: str
    ) -> None:
        """Log a pre-stage hook's error by class, record it once per (campaign, hook,
        provider, class) and count it toward the breaker; the pass goes on. Descriptive
        only: no exception text or payload is stored."""
        descriptor = getattr(provider, "descriptor", None)
        provider_id = str(getattr(descriptor, "provider_id", "") or "")[:80]
        log.error(
            "campaign %s %s hook (%s) runner error: %s",
            ctx.campaign["id"],
            hook,
            provider_id,
            error_class,
        )
        self._actions.append(f"hook_error:{ctx.campaign['id']}:{hook}:{error_class}")
        self._drive_errors.add(error_class)
        try:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                self._emit_once_in(
                    connection,
                    ctx,
                    HOOK_RUNNER_ERROR_EVENT,
                    {"hook": hook, "provider": provider_id, "error_class": error_class[:80]},
                    {name: str(value)[:80] for name, value in detail.items()},
                )
        except (sqlite3.Error, _LeaseLost):  # descriptive only: the pass goes on
            return

    def _stage_os_failed(self, ctx: _Ctx, key: str, error: OSError) -> None:
        """A recorded blob that is gone (``runner_faults.is_missing_blob``, for example one
        retention removed) under one stage: the one filesystem error that may fail a stage. As
        for an escaped refused step: with no attempt that may be running or holding a live grant
        the stage fails closed with ``os_error:<errno>``; otherwise it is recorded and counted,
        never failing a started attempt."""
        name = faults.fault_kind(error)
        stage = self._stage_row(ctx, key)
        live = any(
            attempt["status"] in ACTIVE_ATTEMPT or attempt["status"] == "unknown"
            for attempt in self._attempts(ctx, key)
        )
        if stage["status"] in TERMINAL_STAGE or live:
            self._stage_runner_error(ctx, key, type(error).__name__, errno=name)
            return
        reason = f"os_error:{name}"[:300]
        log.warning("campaign %s stage %s failed closed: %s", ctx.campaign["id"], key, reason)
        self._stage_failed(ctx, key, reason)
        self._actions.append(f"stage_failed:{key}:{reason}")

    def _stage_step_failed(self, ctx: _Ctx, key: str, error: StepFailed) -> None:
        """A refused step that escaped one stage's non-attempt paths (placement, success,
        reconcile, cancel). With no attempt that may be running or holding a live grant, the
        stage fails closed; otherwise it is recorded and the pass goes on (a person or the
        attempt's own evidence path settles it), never failing a started attempt."""
        stage = self._stage_row(ctx, key)
        live = any(
            attempt["status"] in ACTIVE_ATTEMPT or attempt["status"] == "unknown"
            for attempt in self._attempts(ctx, key)
        )
        if stage["status"] in TERMINAL_STAGE or live:
            self._stage_runner_error(
                ctx, key, "StepFailed", step=error.step, step_error_class=error.error_class
            )
            return
        reason = f"step_failed:{error.step}:{error.error_class}"
        log.warning("campaign %s stage %s failed closed: %s", ctx.campaign["id"], key, reason)
        self._stage_failed(ctx, key, reason)
        self._actions.append(f"stage_failed:{key}:{reason}")

    def _stage_runner_error(self, ctx: _Ctx, key: str, error_class: str, **detail: str) -> None:
        """Log one stage's error by class, record it once per (campaign, stage, class) and
        count it toward the breaker; the pass goes on with the next stage. Descriptive only:
        no exception text or payload is stored."""
        log.error("campaign %s stage %s runner error: %s", ctx.campaign["id"], key, error_class)
        self._actions.append(f"error:{ctx.campaign['id']}:{key}:{error_class}")
        self._drive_errors.add(error_class)
        try:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                self._emit_once_in(
                    connection,
                    ctx,
                    STAGE_RUNNER_ERROR_EVENT,
                    {"stage_key": key, "error_class": error_class[:80]},
                    {name: str(value)[:80] for name, value in detail.items()},
                )
        except sqlite3.Error:  # descriptive only: the pass goes on
            return

    # -- the runner breaker -----------------------------------------------------------

    def _count_drive(self, campaign_id: str, raised: str | None, *, complete: bool = True) -> None:
        """Count one drive's error classes. A complete drive clears every class it did not
        raise (a clean one clears all); an incomplete one (deferred or waiting) only adds what
        it raised and clears nothing. A class raised by ``RUNNER_ERROR_THRESHOLD``
        consecutive counted drives trips the breaker."""
        classes = set(self._drive_errors)
        self._drive_errors = set()
        if raised is not None:
            classes.add(raised)
        previous = self._error_streaks.get(campaign_id, {})
        if not classes:
            if complete:
                self._error_streaks.pop(campaign_id, None)
                self._stuck_backoff.pop(campaign_id, None)
            return
        streaks = {name: previous.get(name, 0) + 1 for name in classes}
        if not complete:
            streaks = {**previous, **streaks}
        self._error_streaks[campaign_id] = streaks
        tripped = sorted(name for name, count in streaks.items() if count >= RUNNER_ERROR_THRESHOLD)
        if tripped:
            self._trip_breaker(campaign_id, tripped[0], streaks[tripped[0]])

    def _trip_breaker(self, campaign_id: str, error_class: str, count: int) -> None:
        """Block a running campaign that keeps raising one error class, through the ordinary
        block path: reduce-only, no stage failed and no running attempt, lease or leased grant
        touched, left as they are for a person to reconcile. The block itself settles nothing; a
        later pass of the blocked campaign gives back each never-leased Salad grant, settled at
        zero (``_release_unleased_grants``, ADR 0208 addendum). It stays blocked until a person
        re-approves it (``_drive_blocked``) or cancels it.

        A campaign the breaker cannot block (already blocked, paused, cancelling) gets one
        event per (campaign, status, class) instead, so the loop is visible, never silent; its
        status is unchanged. Only an already blocked campaign's drive also backs off (doubling,
        bounded): a cancelling one keeps its every-pass cancel, settlement of exited attempts
        and release of grants."""
        reason = f"{RUNNER_ERROR_PREFIX}{error_class}"[:300]
        blocked = 0
        status: str | None = None
        try:
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                row = connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
                ).fetchone()
                if row is None:
                    return
                campaign = dict(row)
                blocked = connection.execute(
                    """UPDATE campaigns SET status='blocked',
                    stop_reason=COALESCE(stop_reason, ?), updated_at=?
                    WHERE id=? AND status IN ('running','stopping')""",
                    (reason, _iso(self.now()), campaign_id),
                ).rowcount
                if blocked:
                    payload = {
                        "error_class": error_class[:80],
                        "consecutive": count,
                        "threshold": RUNNER_ERROR_THRESHOLD,
                    }
                    self.store.record_runner_event(
                        connection, campaign, RUNNER_ERROR_EVENT, payload
                    )
                    self.store.record_runner_event(
                        connection,
                        campaign,
                        "campaign.blocked",
                        {"reason": "runner_error", "error_class": error_class[:80]},
                    )
                    self._record_stop_origin(connection, campaign)
                    self._free_campaign_releases(connection, campaign_id, "campaign_blocked")
                else:
                    status = campaign["status"]
                    fingerprint = (status, campaign.get("revision"))
                    ctx = _Ctx(campaign, None, None, 0)  # type: ignore[arg-type]
                    if status == "cancel_requested":
                        self._emit_once_in(
                            connection,
                            ctx,
                            CANCEL_RUNNER_ERROR_EVENT,
                            {"error_class": error_class[:80]},
                            {"threshold": RUNNER_ERROR_THRESHOLD},
                        )
                    elif (campaign.get("stop_reason") or "") != reason:
                        # A breaker block for this same class already names it: no second
                        # event. Any other stuck campaign records the loop once.
                        self._emit_once_in(
                            connection,
                            ctx,
                            STUCK_RUNNER_ERROR_EVENT,
                            {"status": str(status)[:40], "error_class": error_class[:80]},
                            {"consecutive": count, "threshold": RUNNER_ERROR_THRESHOLD},
                        )
        except (sqlite3.Error, _LeaseLost) as error:
            log.error("campaign %s breaker could not block: %s", campaign_id, type(error).__name__)
            return
        if blocked:
            # A resumed campaign starts a fresh count.
            self._error_streaks.pop(campaign_id, None)
            self._stuck_backoff.pop(campaign_id, None)
            log.error("campaign %s blocked: %s", campaign_id, reason)
            self._actions.append(f"blocked:{campaign_id}:{reason}")
            return
        if status != "blocked":
            return
        previous = self._stuck_backoff.get(campaign_id)
        delay = (
            STUCK_BACKOFF_SECONDS
            if previous is None
            else min(previous[1] * 2, MAX_STUCK_BACKOFF_SECONDS)
        )
        self._stuck_backoff[campaign_id] = (
            self.now() + timedelta(seconds=delay),
            delay,
            fingerprint,
        )
        log.error(
            "campaign %s (%s) keeps raising %s: backing off %.0fs",
            campaign_id,
            status,
            error_class[:80],
            delay,
        )
        self._actions.append(f"backing_off:{campaign_id}:{error_class[:80]}")

    def _backing_off(self, campaign_id: str) -> bool:
        """The campaign's breaker back-off still holds: it is unexpired and the campaign row
        (status and revision) is unchanged since it was set."""
        entry = self._stuck_backoff.get(campaign_id)
        if entry is None:
            return False
        until, _delay, fingerprint = entry
        row = self._one("SELECT status, revision FROM campaigns WHERE id=?", (campaign_id,))
        if row is None or (row["status"], row["revision"]) != fingerprint:
            del self._stuck_backoff[campaign_id]
            self._error_streaks.pop(campaign_id, None)
            return False
        return self.now() < until

    def _runner_error_block_stands(self, campaign_id: str, project_id: str) -> bool:
        """A breaker block holds until a person re-approves the campaign after it."""
        row = self._one(
            """SELECT
              (SELECT max(cursor) FROM events WHERE project_id=? AND event_type=?
                AND json_extract(payload_json,'$.campaign_id')=?) AS tripped,
              (SELECT max(cursor) FROM events WHERE project_id=?
                AND event_type='campaign.approved'
                AND json_extract(payload_json,'$.campaign_id')=?) AS approved""",
            (project_id, RUNNER_ERROR_EVENT, campaign_id, project_id, campaign_id),
        )
        if row is None or row["tripped"] is None:
            return False
        return row["approved"] is None or row["approved"] < row["tripped"]

    def _evidence_pass(self, ctx: _Ctx, providers: list[Any] | None = None) -> None:
        """Each provider's optional evidence-only hook (``evidence_pass``): verification of
        recorded outcomes and reduce-only steps only, never a forward step."""
        for provider in self._providers(ctx) if providers is None else providers:
            hook = getattr(provider, "evidence_pass", None)
            if hook is None:
                continue
            try:
                hook(self, ctx)
            except _Waiting:
                continue
            except StepFailed as error:
                # A hook routes its own per-attempt refusals to the attempt-failure path; one
                # that still escapes ends that hook only, never the pass (the stage loop runs).
                self._actions.append(f"evidence_failed:{ctx.campaign['id']}:{error.error_class}")
                self._note_evidence_failed(ctx, provider, error)
                continue
            except (
                _LeaseLost,
                DelegationLapsed,
                StepTransient,
                sqlite3.OperationalError,
                faults.HostFault,
            ):
                raise
            except OSError as error:
                if self._unit_os_error(error) == faults.IO:
                    continue
                self._hook_runner_error(
                    ctx,
                    provider,
                    "evidence_pass",
                    type(error).__name__,
                    errno=faults.fault_kind(error),
                )
            except Exception as error:  # noqa: BLE001 - one hook must not starve the stages
                self._hook_runner_error(ctx, provider, "evidence_pass", type(error).__name__)

    def _note_evidence_failed(self, ctx: _Ctx, provider: Any, error: StepFailed) -> None:
        """One ``campaign.evidence_pass_failed`` event per (campaign, provider, step, class), so a
        refusal that escaped an evidence hook is visible on the campaign, not only as a runner
        action. Descriptive only: it changes no state, and a failure to record it never stops
        the pass."""
        descriptor = getattr(provider, "descriptor", None)
        provider_id = str(getattr(descriptor, "provider_id", "") or "")[:80]
        payload = {
            "provider": provider_id,
            "step": str(error.step)[:80],
            "error_class": str(error.error_class)[:80],
        }
        try:
            with self.store.runner_connection() as connection:
                # Review F1: a runner that lost the lease writes nothing (as in
                # ``_record_blocked_settlements``).
                self._hold_lease(connection)
                seen = connection.execute(
                    """SELECT 1 FROM events WHERE project_id=? AND event_type=?
                    AND json_extract(payload_json,'$.campaign_id')=?
                    AND json_extract(payload_json,'$.provider')=?
                    AND json_extract(payload_json,'$.step')=?
                    AND json_extract(payload_json,'$.error_class')=? LIMIT 1""",
                    (
                        ctx.campaign["project_id"],
                        EVIDENCE_PASS_FAILED_EVENT,
                        ctx.campaign["id"],
                        payload["provider"],
                        payload["step"],
                        payload["error_class"],
                    ),
                ).fetchone()
                if seen is None:
                    self.store.record_runner_event(
                        connection, ctx.campaign, EVIDENCE_PASS_FAILED_EVENT, payload
                    )
        except (sqlite3.Error, _LeaseLost):  # descriptive only: the pass goes on
            return

    def _still_forward_legal(self, ctx: _Ctx) -> bool:
        """The campaign, re-read now, still admits forward steps (``running``/``stopping``)."""
        return self._campaign(ctx.campaign["id"])["status"] in FORWARD_LEGAL_STATUSES

    def _drive_stage_cancel(self, ctx: _Ctx, key: str) -> bool:
        """Unwind one stage a steering request cancelled; True while it owns the stage (ADR 0061).

        The same grant revoke and reconcile path as a campaign cancel runs for this stage only;
        stages that read its output are then skipped like any other dead dependency.
        """
        request = self._one(
            "SELECT * FROM campaign_stage_cancels WHERE campaign_id=? AND stage_key=?",
            (ctx.campaign["id"], key),
        )
        if request is None:
            return False
        stage = self._stage_row(ctx, key)
        if stage["status"] in TERMINAL_STAGE:
            self._finish_stage_cancel(ctx, key, request)
            return True
        if stage["status"] == "pending":
            self._set_stage(ctx, key, status="cancelled")
        elif self._cancel_stage_attempts(ctx, key):
            return True
        self._finish_stage_cancel(ctx, key, request)
        return True

    def _finish_stage_cancel(self, ctx: _Ctx, key: str, request: dict[str, Any]) -> None:
        if request["completed_at"] is not None:
            return
        stage = self._stage_row(ctx, key)
        with self.store.runner_connection() as connection:
            connection.execute(
                "UPDATE campaign_stage_cancels SET completed_at=? WHERE campaign_id=? "
                "AND stage_key=? AND completed_at IS NULL",
                (_iso(self.now()), ctx.campaign["id"], key),
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.stage_cancelled",
                {"stage_key": key, "stage_status": stage["status"], "reason": request["reason"]},
            )

    def _stopping(self, ctx: _Ctx) -> bool:
        return self._campaign(ctx.campaign["id"])["stop_reason"] is not None

    def _advance_stage(self, ctx: _Ctx, key: str) -> bool:
        """Do one unit of progress; True when state changed and another loop may help."""
        if self._budget <= 0:
            return False
        stage = self._stage_row(ctx, key)
        spec_stage = self._spec_stage(ctx, key)
        status = stage["status"]
        if status in TERMINAL_STAGE:
            return False
        attempts = self._attempts(ctx, key)
        latest = attempts[-1] if attempts else None
        # ADR 0060: a stage with alternates is placed afresh whenever it needs a new attempt;
        # placement itself skips an unregistered candidate. Otherwise the stage's (or the live
        # attempt's) provider must still be registered.
        base = ctx.spec.stage(key)
        placing = (
            bool(base.alternates)
            or (base.has_candidates and placement.reroute_due(base, attempts))
            or class_fallback.prestart_attempts(attempts) > 0
        ) and (status == "pending" or latest is None or latest["status"] == "failed_transient")
        if not placing:
            try:
                self._provider(spec_stage)
            except KeyError:
                # The provider registry changed after approval: refuse the stage cleanly.
                return self._stage_failed(ctx, key, "provider_unavailable")
        stopping = self._stopping(ctx)
        if status == "pending":
            sources = [s.stage for s in spec_stage.inputs if s.kind == "stage"]
            states = [self._stage_row(ctx, name)["status"] for name in sources]
            # ADR 0234: a dead input skips the stage (it never runs on a missing input); an input
            # whose outcome is unknown holds it (it never runs on an unproven one) until the
            # input is reconciled. A fail-fast stop still skips every stage not yet admitted.
            if stopping or any(
                state in DEAD_STAGE and state != "blocked_unknown" for state in states
            ):
                self._set_stage(ctx, key, status="skipped")
                return True
            if any(state != "succeeded" for state in states):
                return False
            return self._place_and_reserve(ctx, key, prepare=True)
        if latest is None:
            return self._place_and_reserve(ctx, key)
        attempt_status = latest["status"]
        if attempt_status == "succeeded":
            return self._stage_succeeded(ctx, key, latest)
        if attempt_status in {"failed_permanent"}:
            # A recorded exit code is part of the outcome the campaign reports (ADR 0063).
            code = latest["exit_code"]
            suffix = "" if code is None else f":exit_code={code}"
            failed_as = f"{latest['failure_class']}{suffix}"
            # ADR 0270: an exit-1 crash with empty or already-seen output may be a startup
            # failure, retried from the stage's startup pool; it is considered only after the
            # alternate-profile hold below, which it never bypasses.
            candidate = spec_stage.holdout is None and startup_retry.exit1_candidate(latest)
            # ADR 0308: an infrastructure loss past ``infra_retries`` may be a lost first step,
            # requeued only when the operator turned the rule on (off: decided as before).
            requeue = not candidate and self._first_step_requeue_on(spec_stage, latest)
            # The stop event (if any) and the stage's state change commit in one transaction.
            with self.store.runner_connection() as connection:
                fallback = self._salad_profile_fallback(
                    ctx, key, stage, latest, stopping, connection
                )
                held = fallback.action == salad_fallback.HOLD
                if held:
                    # The strict rule (ADR 0169): no profile move after a possible start; the
                    # stage is held for an explicit retry decision with one stop event.
                    self._mark_stage_unknown(connection, ctx, key, fallback.outcome)
                elif not candidate and not requeue:
                    self._mark_stage_failed(connection, ctx, key, failed_as)
            if held:
                self._actions.append(f"blocked:{key}")
                return False
            if requeue:
                verdict = self._first_step_requeue(ctx, key, stage, latest, stopping)
                if verdict == first_step.WAIT:
                    return False
                if verdict == first_step.RETRY:
                    if self._lease_cap_waiting(ctx, key, spec_stage, latest):
                        return False
                    return self._place_and_reserve(ctx, key)
                with self.store.runner_connection() as connection:
                    self._mark_stage_failed(connection, ctx, key, failed_as)
                return True
            if candidate:
                verdict = self._startup_exit1(
                    ctx, key, spec_stage, stage, attempts, latest, stopping
                )
                if verdict == startup_retry.WAIT:
                    return False
                if verdict == startup_retry.RETRY:
                    if self._lease_cap_waiting(ctx, key, spec_stage, latest):
                        return False
                    return self._place_and_reserve(ctx, key)
                # Not a startup retry: the outcome is decided just as before (no stop event
                # is written when the hold above does not apply).
                with self.store.runner_connection() as connection:
                    self._mark_stage_failed(connection, ctx, key, failed_as)
            return True
        if attempt_status == "refused_budget":
            return False
        if attempt_status == "cancelled":
            self._set_stage(ctx, key, status="skipped")
            return True
        if attempt_status == "unknown":
            if self._auto_reconcile(ctx, key, latest):
                return True
            return self._stage_unknown(ctx, key)
        if attempt_status == "failed_transient":
            if self._holdout_no_retry(ctx, spec_stage, latest):
                # ADR 0068: once the sealed partition was released, it may have reached a
                # worker. No further attempt, not even a not-started requeue (ADR 0046), may
                # release it again: the stage fails and the claim is spent. The claim opens
                # before the release, so an attempt that ended in between released nothing: its
                # claim stays ``opened`` and the ordinary requeue bounds and holds below apply.
                return self._stage_failed(ctx, key, f"holdout_spent:{latest['failure_class']}")
            # An attempt that never started uses an attempt number, not a scientific retry.
            # An infrastructure retry (ADR 0058) has its own bound, not a scientific one, and so
            # does a pre-custody reallocation retry (ADR 0179) and a move to the next candidate
            # after a pre-start failure (ADR 0060 addendum).
            realloc_used = reallocation_attempts(attempts)
            moved = class_fallback.prestart_attempts(attempts)
            exit1_ids = self._startup_exit1_ids(ctx, attempts)
            scientific = (
                stage["attempts_used"]
                - not_started_count(attempts)
                - infra_attempts(attempts)
                - realloc_used
                - len(exit1_ids)
                - moved
                - lease_cap.capped_attempts(attempts)
            )
            startup_used = startup_retry.startup_used(attempts, exit1_ids)
            if (
                latest["failure_class"] in STARTUP_POOL_CLASSES
                and startup_used > spec_stage.retry.startup_pool
            ):
                # ADR 0179: the bound on fresh attempts after a pre-custody reallocation; since
                # ADR 0270 one pool with the startup exit-1 retries and ``startup_retries``, and
                # since ADR 0300 with exits before custody too.
                if self._first_step_requeue_on(spec_stage, latest):
                    # ADR 0308: a lost first step may be requeued (opt-in, time-bounded).
                    verdict = self._first_step_requeue(ctx, key, stage, latest, stopping)
                    if verdict == first_step.WAIT:
                        return False
                    if verdict == first_step.RETRY:
                        if self._lease_cap_waiting(ctx, key, spec_stage, latest):
                            return False
                        return self._place_and_reserve(ctx, key)
                return self._stage_failed(ctx, key, f"{latest['failure_class']}_exhausted")
            # A sibling's failure ends scientific retries, not this stage's own 0 cent
            # infrastructure retries: those keep their approved bound (infra_retries was
            # already compared when the attempt was classified, max_class_fallbacks just
            # below), and the scientific bound and the attempt-number cap still bind.
            sibling_stop = stopping and is_stage_failure_stop(
                self._campaign(ctx.campaign["id"])["stop_reason"]
            )
            kept = sibling_stop and keeps_retry(latest["failure_class"])
            if (
                (not stopping or kept)
                and latest["failure_class"] == class_fallback.PRESTART_NO_SPEND
                and (
                    moved + self._timeout_move_count(ctx, key) > base.retry.max_class_fallbacks
                    or stage["attempts_used"] >= MAX_ATTEMPT_NUMBERS
                )
            ):
                return self._stage_failed(ctx, key, class_fallback.EXHAUSTED)
            if (
                (stopping and not kept)
                or scientific >= spec_stage.retry.max_attempts
                or stage["attempts_used"] >= MAX_ATTEMPT_NUMBERS
            ):
                if sibling_stop and latest["failure_class"] == NOT_STARTED:
                    # Never admitted: ended without a charge by the stop, not by a retry bound.
                    return self._stage_failed(ctx, key, f"{NOT_STARTED}_campaign_stopped")
                return self._stage_failed(ctx, key, f"{latest['failure_class']}_exhausted")
            if (
                latest["failure_class"] in STARTUP_BACKOFF_CLASSES
                or (
                    latest["failure_class"] == REALLOCATED_PRECUSTODY
                    and spec_stage.retry.startup_retries > 0
                )
            ) and not startup_retry.backoff_due(
                self._startup_ended_at(ctx, key, latest), startup_used, self.now()
            ):
                # ADR 0270: a stage that opted into startup retries backs off 1, 3, 10 minutes
                # from the failure's recorded end (a spec without them keeps its approved
                # immediate retry). ADR 0300: an exit before custody always backs off (the class
                # is new, so no approved immediate retry exists to keep; it only delays). ADR 0303:
                # so does a start with nothing run after the claim.
                self._actions.append(f"startup_backoff:{key}:{latest['attempt']}")
                return False
            if self._lease_cap_waiting(ctx, key, spec_stage, latest):
                return False
            if self._queue_wait_holding(ctx, key, latest):
                return False
            if self._provider_wait_holding(ctx, key):
                return False
            return self._place_and_reserve(ctx, key)
        try:
            return self._advance_attempt(ctx, stage, spec_stage, latest)
        except StepHeld as held:
            # ADR 0237: a verified run's refused bookkeeping step holds the attempt; the stage
            # stays running and the other stages go on.
            self._bookkeeping_held(ctx, key, latest, held)
            return False
        except StepFailed as error:
            self._attempt_failed(ctx, key, latest, error.error_class, error.detail)
            return True
        except _Waiting:
            return False

    def _startup_exit1_ids(self, ctx: _Ctx, attempts: list[dict[str, Any]]) -> set[str]:
        """ADR 0270: ids of the stage's exit-1 attempts already retried as startup failures,
        read from their recorded events (never re-decided from facts that may change later)."""
        candidates = [a for a in attempts if startup_retry.exit1_candidate(a)]
        if not candidates:
            return set()
        with self.store.runner_connection() as connection:
            return {
                a["id"]
                for a in candidates
                if self.emit_seen(
                    connection, ctx, startup_retry.STARTUP_RETRY_EVENT, {"attempt_id": a["id"]}
                )
            }

    def _startup_ended_at(self, ctx: _Ctx, key: str, latest: Mapping[str, Any]) -> datetime | None:
        """ADR 0270: the startup failure's end, recorded once when the runner first reads it
        (the row's ``updated_at`` as read then) and read back from that event afterwards, so a
        later write to the row (settlement) never restarts the facts wait or the backoff."""
        match = {"attempt_id": latest["id"]}
        event = startup_retry.STARTUP_FAILURE_EVENT
        with self.store.runner_connection() as connection:
            if not self.emit_seen(connection, ctx, event, match):
                now = self.now()
                seen = startup_retry.parse_time(latest.get("updated_at"))
                ended = now if seen is None or seen > now else seen
                self._hold_lease(connection)
                self._emit_once_in(
                    connection,
                    ctx,
                    event,
                    match,
                    {
                        "stage_key": key,
                        "attempt": latest["attempt"],
                        "failure_class": latest["failure_class"],
                        "ended_at": ended.isoformat(),
                    },
                )
            row = connection.execute(
                """SELECT payload_json FROM events WHERE event_type=? AND org_id=?
                AND project_id=? AND json_extract(payload_json,'$.campaign_id')=?
                AND json_extract(payload_json,'$.attempt_id')=? ORDER BY cursor LIMIT 1""",
                (
                    event,
                    ctx.campaign["org_id"],
                    ctx.campaign["project_id"],
                    ctx.campaign["id"],
                    latest["id"],
                ),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None
        return startup_retry.parse_time(payload.get("ended_at")) if type(payload) is dict else None

    def _first_step_requeue_on(self, spec_stage: NormalStage, latest: Mapping[str, Any]) -> bool:
        """ADR 0308: the operator turned the rule on for this stage's provider, the stage holds
        no sealed holdout and the latest attempt's class is an infrastructure or startup one."""
        if spec_stage.holdout is not None or not first_step.eligible_class(latest["failure_class"]):
            return False
        try:
            provider = self._provider(spec_stage)
        except KeyError:
            return False
        minutes = getattr(provider, "first_step_requeue_minutes", None)
        return type(minutes) is int and minutes > 0

    def _first_step_requeue_records(self, ctx: _Ctx, key: str) -> list[dict[str, Any]]:
        """The stage's recorded requeue decisions, oldest first (unreadable payloads skipped)."""
        rows = self._rows(
            """SELECT payload_json FROM events WHERE event_type=? AND org_id=? AND project_id=?
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.stage_key')=? ORDER BY cursor""",
            (
                first_step.FIRST_STEP_REQUEUE_EVENT,
                ctx.campaign["org_id"],
                ctx.campaign["project_id"],
                ctx.campaign["id"],
                key,
            ),
        )
        records = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if type(payload) is dict:
                records.append(payload)
        return records

    def _stage_inputs(self, ctx: _Ctx, key: str) -> set[str]:
        """Every stage ``key`` reads from, directly or through another stage."""
        seen: set[str] = set()
        todo = [key]
        while todo:
            for source in ctx.spec.stage(todo.pop()).inputs:
                if source.kind == "stage" and source.stage not in seen:
                    seen.add(source.stage)
                    todo.append(source.stage)
        return seen

    def _first_step_requeue(
        self,
        ctx: _Ctx,
        key: str,
        stage: Mapping[str, Any],
        latest: Mapping[str, Any],
        stopping: bool,
    ) -> str:
        """ADR 0308: RETRY, WAIT or NO for an eligible loss of a stage whose own pool is spent.

        A decision is recorded once (match: attempt_id) with its due time; a restart reads it
        back and never re-decides it. NO when the campaign is stopping, the attempt-number cap
        is reached, a later stage has an attempt or the window has closed."""
        records = self._first_step_requeue_records(ctx, key)
        match = {"attempt_id": latest["id"]}
        mine = next((r for r in records if r.get("attempt_id") == latest["id"]), None)
        if mine is not None:
            if stopping:
                with self.store.runner_connection() as connection:
                    self._hold_lease(connection)
                    self._emit_once_in(
                        connection,
                        ctx,
                        first_step.FIRST_STEP_REQUEUE_CANCELLED_EVENT,
                        match,
                        {
                            "stage_key": key,
                            "attempt": latest["attempt"],
                            "reason": "campaign_stopping",
                        },
                    )
                return first_step.NO
            due = startup_retry.parse_time(mine.get("due_at"))
            if due is None:
                return first_step.NO
            if self.now() < due:
                self._actions.append(f"first_step_requeue:{key}:{latest['attempt']}")
                return first_step.WAIT
            return first_step.RETRY
        if stopping or stage["attempts_used"] >= MAX_ATTEMPT_NUMBERS:
            return first_step.NO
        attempted = [
            row["stage_key"]
            for row in self._rows(
                "SELECT DISTINCT stage_key FROM campaign_stage_attempts WHERE campaign_id=?",
                (ctx.campaign["id"],),
            )
        ]
        if first_step.later_stage_ran(attempted, key, self._stage_inputs(ctx, key)):
            return first_step.NO
        provider = self._provider(self._spec_stage(ctx, key))
        minutes = int(provider.first_step_requeue_minutes)  # type: ignore[attr-defined]
        now = self.now()
        seen = startup_retry.parse_time(latest.get("updated_at"))
        ended = now if seen is None or seen > now else seen
        decision = first_step.decide(records, ended, now, minutes)
        base = {
            "stage_key": key,
            "attempt": latest["attempt"],
            "failure_class": latest["failure_class"],
        }
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            if decision is None:
                self._emit_once_in(
                    connection,
                    ctx,
                    first_step.FIRST_STEP_REQUEUE_ENDED_EVENT,
                    match,
                    {**base, "window_minutes": minutes, "requeues": len(records)},
                )
                return first_step.NO
            self._emit_once_in(
                connection, ctx, first_step.FIRST_STEP_REQUEUE_EVENT, match, {**base, **decision}
            )
        if now < (startup_retry.parse_time(decision["due_at"]) or now):
            self._actions.append(f"first_step_requeue:{key}:{latest['attempt']}")
            return first_step.WAIT
        return first_step.RETRY

    def _startup_exit1(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        stage: Mapping[str, Any],
        attempts: list[dict[str, Any]],
        latest: Mapping[str, Any],
        stopping: bool,
    ) -> str:
        """ADR 0270: RETRY, WAIT or NO for the stage's latest attempt, a permanent failure.

        RETRY only when the attempt is an exit-1 crash the recorded facts class as a startup
        failure, the campaign is not stopping, the stage holds no sealed holdout, the exit-1
        part of its startup pool (``startup_retries``), the pool itself and the attempt-number
        cap have room, and the backoff has passed. The decision is recorded as one event
        (match: attempt_id) only then, just before the successor is placed. A restart between
        the two places it on the next tick and never re-decides it; a campaign that began
        stopping in between records that the retry was cancelled."""
        if spec_stage.holdout is not None or not startup_retry.exit1_candidate(latest):
            # A sealed holdout keeps its single attempt (ADR 0068): never a startup retry.
            return startup_retry.NO
        exit1_ids = self._startup_exit1_ids(ctx, attempts)
        match = {"attempt_id": latest["id"]}
        if latest["id"] in exit1_ids:
            if not stopping:
                return startup_retry.RETRY
            # Recorded, but the campaign began stopping before the successor was placed: the
            # recorded retry never runs, and the audit trail says so.
            with self.store.runner_connection() as connection:
                self._hold_lease(connection)
                self._emit_once_in(
                    connection,
                    ctx,
                    startup_retry.STARTUP_RETRY_CANCELLED_EVENT,
                    match,
                    {"stage_key": key, "attempt": latest["attempt"], "reason": "campaign_stopping"},
                )
            return startup_retry.NO
        if stopping or stage["attempts_used"] >= MAX_ATTEMPT_NUMBERS:
            return startup_retry.NO
        if not startup_retry.exit1_room(spec_stage.retry, attempts, exit1_ids):
            return startup_retry.NO
        ended_at = self._startup_ended_at(ctx, key, latest)
        with self.store.runner_connection() as connection:
            verdict = startup_retry.exit1_verdict(
                connection, latest, ctx.campaign["org_id"], self.now(), ended_at
            )
        if verdict != startup_retry.RETRY:
            return verdict
        used = startup_retry.startup_used(attempts, exit1_ids) + 1
        if not startup_retry.backoff_due(ended_at, used, self.now()):
            self._actions.append(f"startup_backoff:{key}:{latest['attempt']}")
            return startup_retry.WAIT
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            self._emit_once_in(
                connection,
                ctx,
                startup_retry.STARTUP_RETRY_EVENT,
                match,
                {
                    "stage_key": key,
                    "attempt": latest["attempt"],
                    "class": startup_retry.STARTUP_EXIT1,
                    "startup_used": used,
                    "startup_pool": spec_stage.retry.startup_pool,
                    "exit1_limit": spec_stage.retry.startup_retries,
                },
            )
        return startup_retry.RETRY

    def _verified_hold(
        self, ctx: _Ctx, key: str, spec_stage: NormalStage, number: int
    ) -> Callable[[], bool]:
        """ADR 0237: whether attempt ``number`` is verified (past its exit, and the provider's
        observation is ``succeeded``), read fresh when a bookkeeping step is refused. Only a
        definite answer counts: a temporary fault while reading (a locked or busy database, a
        timeout, a brief I/O error) defers the step as a ``StepTransient`` and a host fault
        pauses the runner, so neither fails a verified run. Any other error reading it is a
        definite "not verified", and the refusal fails the attempt as before."""

        def verified() -> bool:
            try:
                row = self._one(
                    "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
                    "AND attempt=?",
                    (ctx.campaign["id"], key, number),
                )
                if row is None or row["status"] not in VERIFIED_ATTEMPT:
                    return False
                if not self._attempt_passed(spec_stage, dict(row)):
                    return False
                return not self._cancel_overrides_success(row)
            except (StepTransient, faults.HostFault, _LeaseLost, _Waiting):
                raise
            except Exception as error:  # noqa: BLE001 - classified below
                kind = faults.classify(error, self.state_dir)
                if kind == faults.ENVIRONMENT:
                    raise faults.HostFault(faults.fault_kind(error), type(error).__name__) from None
                if kind in faults.REPLAYABLE:
                    raise StepTransient(
                        f"verified check deferred: {type(error).__name__}", kind=kind
                    ) from None
                return False

        return verified

    def _cancel_overrides_success(self, attempt: Mapping[str, Any]) -> bool:
        """The resolution store's own outcome rule (ADR 0075 amendment): an operation whose
        cancel was requested, other than the live check's own stop of a verified pass, can never
        resolve as a success, so its run is not verified and a refusal fails it as before. No
        ``operation_id`` or no ``external_operations`` row counts as no cancel (a hold where the
        store would refuse, never a failure or a settlement: ADR 0237)."""
        if attempt["operation_id"] is None:
            return False
        from .campaign_completion_cancel import completion_evidence

        with self.store.runner_connection() as connection:
            operation = connection.execute(
                "SELECT desired_state FROM external_operations WHERE operation_id=?",
                (attempt["operation_id"],),
            ).fetchone()
            if operation is None or operation["desired_state"] == "admitted":
                return False
            evidence, _refusal = completion_evidence(connection, attempt["operation_id"])
        return evidence is None

    def _bookkeeping_held(
        self, ctx: _Ctx, key: str, attempt: Mapping[str, Any], held: StepHeld
    ) -> None:
        """One event per held try, and one ``needs operator`` event past the bound."""
        match = {
            "attempt_id": attempt["id"],
            "step": held.step,
            "held_tries": held.tries,
        }
        body = {
            "stage_key": key,
            "attempt": attempt["attempt"],
            "held_class": held.held_class,
            "limit": bookkeeping.HELD_REPLAY_LIMIT,
            # ADR 0262: why it is held, as a closed code and a bounded, redacted message.
            **(held.reason or {}),
        }
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            self._emit_once_in(connection, ctx, bookkeeping.HELD_EVENT, match, body)
            if held.needs_operator:
                self._emit_once_in(
                    connection,
                    ctx,
                    bookkeeping.NEEDS_OPERATOR_EVENT,
                    match,
                    {
                        **body,
                        "needs_operator": bookkeeping.needs_operator(held.step, held.held_class),
                    },
                )
        state = "needs_operator" if held.needs_operator else "held"
        self._actions.append(f"{state}:{key}:{attempt['attempt']}:{held.step}:{held.tries}")

    def _timeout_move_count(self, ctx: _Ctx, key: str) -> int:
        """Allocation-timeout profile moves of the stage (they share
        ``retry.max_class_fallbacks`` with the pre-start moves)."""
        with self.store.runner_connection() as connection:
            return len(salad_fallback.timeout_moves(connection, ctx.campaign, key))

    def _salad_profile_fallback(
        self,
        ctx: _Ctx,
        key: str,
        stage: Mapping[str, Any],
        latest: Mapping[str, Any],
        stopping: bool,
        connection: sqlite3.Connection,
    ) -> salad_fallback.Verdict:
        """ADR 0151 with the strict rule of ADR 0169: after a failed attempt of a stage that lists
        alternate profiles, whether the stage is held for an explicit retry decision (the run
        ended unstable after a possible start, or a pre-start move was not covered) or nothing
        changes. It never moves the stage to another profile.

        Only a stage whose approved spec lists alternate profiles (or whose profiles the operator
        chains fallbacks after, when its ``max_class_fallbacks`` allows a move) is read; a
        stopping campaign
        keeps the existing behavior. Runs in ``connection``, where the caller applies the
        verdict to the stage."""
        base = ctx.spec.stage(key)
        approved = self._on_candidate(base, stage["provider_id"]) if base.has_candidates else base
        if not salad_fallback.reads_fallback(approved) or stopping:
            return salad_fallback.Verdict(None)
        return salad_fallback.after_failure(self, ctx, key, approved, dict(latest), connection)

    # -- placement (ADR 0060) ---------------------------------------------------------

    def _place_and_reserve(self, ctx: _Ctx, key: str, *, prepare: bool = False) -> bool:
        """Place the stage's next attempt on an approved candidate, prepare it there and
        reserve its hold. A stage that names one provider keeps the single-provider path.

        ADR 0060 section 5a: ``alternate_providers`` and ADR 0058's ``retry.reroute_providers``
        are one candidate list, so an infrastructure retry is placed here like any attempt. A
        stage with reroute targets but no alternates is placed only when a reroute can apply;
        its other attempts keep the single-provider path exactly as ADR 0058 had it."""
        if self._reservation_held_back(ctx, key):
            return False
        base = ctx.spec.stage(key)
        attempts = self._attempts(ctx, key)
        # ADR 0060 addendum: after a pre-start failure the next attempt is placed (every
        # check runs again on the next class), even for a stage that names one provider.
        moved = class_fallback.prestart_attempts(attempts) > 0
        if not moved and (
            not base.has_candidates
            or (not base.alternates and not placement.reroute_due(base, attempts))
        ):
            floor = self._single_provider_floor(ctx, base)
            if floor is not None:
                # The one provider's executor image is below the stage's runtime floor: refused
                # with the closed reason before anything is prepared or held (never retried).
                # Placement checks the floor before input admission and the image pull size.
                number = self._stage_row(ctx, key)["attempts_used"] + 1
                refused = placement.Decision((base.provider,), None, (floor,))
                return self._placement_refused(ctx, key, number, refused)
            refused = self._image_pull_preflight(ctx, key, base)
            if refused is not None:
                return refused
            verdict = self._single_provider_guard(ctx, key, base)
            if verdict != "go":
                return verdict == "failed"
            if prepare:
                progress = self._prepare_stage(self._provider(base), ctx, key)
                if progress != "ready":
                    return progress == "progress"
            return self._reserve(ctx, key)
        stage_row = self._stage_row(ctx, key)
        number = stage_row["attempts_used"] + 1
        with self.store.runner_connection() as connection:
            record = placement.recorded(connection, ctx.campaign, key, number)
        if record is None:
            decision = self._decide_placement(ctx, key, base, stage_row)
            if decision.chosen is None:
                return self._placement_refused(ctx, key, number, decision)
            self._record_placement(ctx, key, number, decision)
            chosen = decision.chosen
        else:
            chosen = record["provider_id"]  # binding for this attempt number once recorded
        spec_stage = self._on_candidate(base, chosen)
        try:
            provider = self._provider(spec_stage)
        except KeyError:
            return self._stage_failed(ctx, key, "provider_unavailable")
        # A provider's preparation (Salad scaffolding, for example) may take several ticks or
        # wait for a person, so it runs before every reservation on this path until it says
        # ``ready``; nothing is reserved before. No earlier attempt is taken as proof that the
        # provider is still prepared (a stage may move A -> B -> A): ``prepare`` is idempotent
        # and returns ``ready`` without effects once its work stands (ComputeProvider).
        progress = self._prepare_stage(provider, ctx, key)
        if progress != "ready":
            return progress == "progress"
        return self._reserve(ctx, key)

    def _prepare_stage(self, provider: Any, ctx: _Ctx, key: str) -> str:
        """``provider.prepare`` for the stage's next attempt. It runs before any reservation,
        grant or hold of that attempt, so a refused preparation step (recorded, it would
        replay the same refusal every tick) fails the stage closed: ``progress``."""
        try:
            return provider.prepare(self, ctx, key)
        except StepFailed as error:
            reason = f"prepare_refused:{error.step}:{error.error_class}"
            log.warning("campaign %s stage %s %s", ctx.campaign["id"], key, reason)
            self._stage_failed(ctx, key, reason)
            self._actions.append(f"stage_failed:{key}:{reason}")
            return "progress"

    def _image_pull_preflight(self, ctx: _Ctx, key: str, base: NormalStage) -> bool | None:
        """The image pull-size preflight for a stage that is not placed: the recorded section,
        once per attempt number. None means go on; a strict provider's over-limit image ends
        the stage (True: the tick made progress), after the trust and licence checks."""
        try:
            section = image_pull.evaluate(self._provider(base), base)
        except KeyError:
            return None
        if section is None:
            return None
        if section["status"] == "refused":
            # Trust and licence refusals come first, as at placement: a stage whose inputs may
            # not go to the provider reports that, never an image-size refusal.
            refused = self._inputs_refused(ctx, key, record=False)
            if refused is not None:
                return refused
        number = self._stage_row(ctx, key)["attempts_used"] + 1
        with self.store.runner_connection() as connection:
            self._emit_once_in(
                connection,
                ctx,
                image_pull.EVENT,
                {"stage_key": key, "attempt": number},
                {
                    k: v
                    for k, v in image_pull.event_payload(
                        key, number, base.provider, section
                    ).items()
                    if k not in ("stage_key", "attempt")
                },
            )
        if section["status"] == "refused":
            return self._stage_failed(ctx, key, image_pull.REFUSED_REASON)
        return None

    def _single_provider_floor(self, ctx: _Ctx, base: NormalStage) -> placement.Skip | None:
        """The runtime image floor for a stage that is not placed: its own provider's image
        must declare what the stage's pinned-fetch manifest needs (``runtime_floor_skip``), read
        for the profile its attempt actually runs on (``placement.placed_stage``)."""
        try:
            provider = self._provider(base)
        except KeyError:
            return None  # the registry check upstream fails the stage with its own reason
        return placement.runtime_floor_skip(provider, base, placement.placed_stage(self, ctx, base))

    def _single_provider_guard(self, ctx: _Ctx, key: str, base: NormalStage) -> str:
        """ADR 0107 for a stage that is not placed (one provider): a heavy stage on a local
        provider while a remote profile is registered records its warning once per attempt
        number (warn) or waits with the reason (refuse): ``go`` or ``wait``. With no explicit
        fallback reason (amendment 2026-11-23b) the stage fails instead (``failed``) unless the
        operator set ``heavy_unexplained_local: warn``."""
        with self.connection() as connection:
            guard = heavy_guard.applies(connection, ctx.campaign, base)
        if guard is None or not guard.is_local(base.provider):
            return "go"
        number = self._stage_row(ctx, key)["attempts_used"] + 1
        attempts = self._attempts(ctx, key)
        # A remote listed only in ``retry.reroute_providers`` is skipped as on the placement
        # path (``infra_retry_only``), so both paths give the same reasons.
        _, excluded = placement.candidate_order(base, attempts)
        codes, detail = heavy_guard.reasons(
            guard, base, base.provider, excluded.values(), None, None, attempts
        )
        if guard.refuses_unexplained(codes, detail):
            block = heavy_guard.record(
                guard, codes, detail, refused=True, code=heavy_guard.UNEXPLAINED_REASON
            )
            self._heavy_local_refused(ctx, key, number, base.provider, block)
            return "failed"
        with self.store.runner_connection() as connection:
            if guard.mode == "refuse":
                block = heavy_guard.record(guard, codes, detail, refused=True)
                skip = placement.Skip(base.provider, heavy_guard.REFUSED_REASON, ",".join(codes))
                self._emit_once_in(
                    connection,
                    ctx,
                    placement.WAITING_EVENT,
                    {
                        "stage_key": key,
                        "attempt": number,
                        "signature": f"{skip.provider_id}:{skip.reason}",
                    },
                    {"skipped": [skip.payload()], "steering": None, "heavy_guard": block},
                )
                return "wait"
            block = heavy_guard.record(guard, codes, detail)
            self._emit_once_in(
                connection,
                ctx,
                heavy_guard.EVENT,
                {"stage_key": key, "attempt": number},
                {
                    k: v
                    for k, v in heavy_guard.event_payload(key, number, base.provider, block).items()
                    if k not in ("stage_key", "attempt")
                },
            )
        return "go"

    def _heavy_local_refused(
        self, ctx: _Ctx, key: str, number: int, provider_id: str, block: Mapping[str, Any]
    ) -> bool:
        """ADR 0107 amendment 2026-11-23b: a heavy stage would land on ``provider_id`` (local)
        with no explicit fallback reason. One ``campaign.heavy_stage_local_refused`` event and
        the stage failure (stop reason ``heavy_local_unexplained``) in one transaction; nothing
        is placed, held or run."""
        with self.store.runner_connection() as connection:
            self._emit_once_in(
                connection,
                ctx,
                heavy_guard.REFUSED_EVENT,
                {"stage_key": key, "attempt": number},
                {
                    k: v
                    for k, v in heavy_guard.event_payload(key, number, provider_id, block).items()
                    if k not in ("stage_key", "attempt")
                },
            )
            self._mark_stage_failed(connection, ctx, key, heavy_guard.UNEXPLAINED_REASON)
        self._actions.append(f"heavy_local_refused:{key}:{number}")
        return True

    def _decide_placement(
        self, ctx: _Ctx, key: str, base: NormalStage, stage_row: Mapping[str, Any]
    ) -> placement.Decision:
        free_retry = self._narrow_exposure(ctx, key)

        def exposure_open(connection: sqlite3.Connection) -> bool:
            return any(
                self._provider_exposure(provider, connection, ctx.campaign["id"], free_retry)
                for provider in self._providers(ctx)
            ) or self._dropped_provider_exposure(connection, ctx, ctx.campaign["id"])

        # Once the stage's task plan binds an execution spec, a later attempt may move only to
        # a candidate that runs the identical spec (same image, argv and limits).
        mismatched: dict[str, placement.Skip] = {}
        if stage_row["prep_phase"] not in (None, "none", "task_created", "input_ready"):
            digest = stage_row["input_snapshot_digest"] or "0" * 64
            try:
                current = self._on_candidate(base, stage_row["provider_id"])
                planned = self._provider(current).execution_spec(current, digest)
            except KeyError:
                planned = None
            for pid in base.candidate_ids if planned is not None else ():
                stage = self._on_candidate(base, pid)
                try:
                    same = self._provider(stage).execution_spec(stage, digest) == planned
                except KeyError:
                    continue  # unregistered: the decision records that reason itself
                if not same:
                    mismatched[pid] = placement.Skip(
                        pid, "plan_mismatch", "differs from the stage's task plan"
                    )
        # ADR 0067: a candidate whose attempt ended on a resource limit is not chosen again
        # unless its free memory is shown above the limit (a time-budget stop never is).
        attempts = self._attempts(ctx, key)
        if attempts and attempts[-1]["failure_class"] in RESOURCE_LIMIT_CLASSES:
            for pid in base.candidate_ids:
                blocked = self._resource_limit_retry_blocked(ctx, key, attempts, pid)
                if blocked is not None:
                    mismatched.setdefault(
                        pid,
                        placement.Skip(
                            pid,
                            "resource_limit_last_attempt",
                            "ended on a resource limit; "
                            + (
                                "a time-budget stop is not repeated there"
                                if blocked["blocked_by"] == "time_budget_not_raisable"
                                else "free memory not shown above its limit"
                            ),
                        ),
                    )
        return placement.decide(
            self, ctx, base, exposure_open, extra_skip=mismatched, attempts=attempts
        )

    def _record_placement(
        self, ctx: _Ctx, key: str, number: int, decision: placement.Decision
    ) -> None:
        """The choice and every skip reason, with the stage's current provider, in one
        transaction (the receipt and tessera_get_campaign read them back)."""
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
                provider_id=decision.chosen,
            )
            self.store.record_runner_event(
                connection, ctx.campaign, placement.PLACED_EVENT, decision.payload(key, number)
            )
            if decision.heavy_guard is not None and decision.chosen is not None:
                # ADR 0107: the heavy stage's local fallback, once, with the placement.
                self.store.record_runner_event(
                    connection,
                    ctx.campaign,
                    heavy_guard.EVENT,
                    heavy_guard.event_payload(key, number, decision.chosen, decision.heavy_guard),
                )
            try:
                chosen = self._on_candidate(ctx.spec.stage(key), decision.chosen)
                section = image_pull.evaluate(self._provider(chosen), chosen)
            except KeyError:
                section = None
            if section is not None:
                self._emit_once_in(
                    connection,
                    ctx,
                    image_pull.EVENT,
                    {"stage_key": key, "attempt": number},
                    {
                        k: v
                        for k, v in image_pull.event_payload(
                            key, number, decision.chosen, section
                        ).items()
                        if k not in ("stage_key", "attempt")
                    },
                )
        self._actions.append(f"placed:{key}:{number}:{decision.chosen}")

    def _placement_refused(
        self, ctx: _Ctx, key: str, number: int, decision: placement.Decision
    ) -> bool:
        """No candidate may run now. Wait while a reason can clear on its own; otherwise end
        the stage as a single-provider stage would, never on an unapproved destination."""
        payload = decision.payload(key, number)
        if decision.waiting:
            signature = ",".join(f"{s.provider_id}:{s.reason}" for s in decision.skipped)
            waiting = {"skipped": payload["skipped"], "steering": payload["steering"]}
            if decision.heavy_guard is not None:
                waiting["heavy_guard"] = decision.heavy_guard  # ADR 0107 refusal
            self.emit_once(
                ctx,
                placement.WAITING_EVENT,
                {"stage_key": key, "attempt": number, "signature": signature},
                waiting,
            )
            return False
        budget = next((s for s in decision.skipped if s.reason == "over_campaign_budget"), None)
        if budget is not None:
            # A truthful budget refusal on the first candidate the cap refused: the recorded
            # attempt and stop reason are the single-provider ones (ADR 0038). ``prepare`` is
            # deliberately not run: the refused attempt takes no hold, release or grant and runs
            # nothing, so the provider is never asked to scaffold work that will not happen.
            self._record_placement(
                ctx,
                key,
                number,
                placement.Decision(
                    decision.candidates,
                    budget.provider_id,
                    tuple(s for s in decision.skipped if s is not budget),
                    decision.steering,
                    self._on_candidate(ctx.spec.stage(key), budget.provider_id).max_exposure_cents,
                    budget_refusal=True,
                    preference=decision.preference,
                ),
            )
            return self._reserve(ctx, key)
        self.emit_once(
            ctx,
            placement.WAITING_EVENT,
            {"stage_key": key, "attempt": number, "signature": "refused"},
            {
                "candidates": payload["candidates"],
                "skipped": payload["skipped"],
                "steering": payload["steering"],
                "final": True,
            },
        )
        reason = placement.failure_reason(decision)
        if reason == heavy_guard.UNEXPLAINED_REASON and decision.heavy_guard is not None:
            refused = next(s for s in decision.skipped if s.reason == reason)
            return self._heavy_local_refused(
                ctx, key, number, refused.provider_id, decision.heavy_guard
            )
        if reason == "resource_limit_no_provider":
            attempts = self._attempts(ctx, key)
            self.emit_once(
                ctx,
                "campaign.stage_resource_limit_no_provider",
                {"stage_key": key, "after_attempt": attempts[-1]["attempt"]},
                {
                    "reason": attempts[-1]["failure_class"],
                    "blocked_by": "no_other_candidate",
                    "skipped": payload["skipped"],
                },
            )
        return self._stage_failed(ctx, key, reason)

    # -- reservation ----------------------------------------------------------------

    def _reservation_held_back(self, ctx: _Ctx, key: str) -> bool:
        """ADR 0061: an agent's or person's pause and per-campaign concurrency limit, then the
        spec's own ``max_parallel_stages`` when the campaign opted into parallel stages.

        All only delay NEW reservations of a stage; an attempt already running, its settlement,
        cancellation and the deadline are unaffected. Each wait is recorded once.
        """
        steering = self._one(
            "SELECT * FROM campaign_steering WHERE campaign_id=?", (ctx.campaign["id"],)
        )
        if steering is None:
            return ctx.spec.parallel and self._parallel_held_back(ctx, key)
        if steering["paused"]:
            self.emit_once(
                ctx,
                "campaign.stage_waiting_paused",
                {"stage_key": key, "pause_count": steering["pause_count"]},
                {},
            )
            return True
        limit = steering["max_concurrent_stages"]
        if limit is not None:
            busy = self._busy_stages(ctx, key)
            if busy >= limit:
                self.emit_once(
                    ctx,
                    "campaign.stage_waiting_concurrency",
                    {"stage_key": key, "limit": limit},
                    {"running_stages": busy},
                )
                return True
        return ctx.spec.parallel and self._parallel_held_back(ctx, key)

    def _busy_stages(self, ctx: _Ctx, key: str) -> int:
        """Other stages of the campaign with an unfinished attempt."""
        marks = ",".join("?" for _ in ACTIVE_ATTEMPT)
        busy = self._one(
            # ADR 0234: a held stage's unknown attempt may still be running on its
            # provider, so it counts as busy until it settles.
            f"""SELECT count(DISTINCT stage_key) AS n FROM campaign_stage_attempts
            WHERE campaign_id=? AND stage_key<>? AND status IN ({marks}, 'unknown')""",
            (ctx.campaign["id"], key, *sorted(ACTIVE_ATTEMPT)),
        )
        return int(busy["n"])

    def _parallel_held_back(self, ctx: _Ctx, key: str) -> bool:
        """The campaign's own ``max_parallel_stages`` bound (above 1 only): a stage waits while
        that many other stages hold an unfinished attempt. Counted like the steering limit
        (unknown attempts included), and the lower of the two binds. One event per wait."""
        limit = ctx.spec.max_parallel_stages
        busy = self._busy_stages(ctx, key)
        if busy < limit:
            return False
        self.emit_once(
            ctx,
            PARALLEL_WAITING_EVENT,
            {"stage_key": key, "limit": limit},
            {"running_stages": busy},
        )
        self._actions.append(f"waiting:{key}:max_parallel_stages")
        return True

    def _resource_limit_retry_blocked(
        self, ctx: _Ctx, key: str, attempts: list[dict[str, Any]], provider_id: str
    ) -> dict[str, Any] | None:
        """Why the stage may not run again on ``provider_id`` after a resource-limit stop
        (ADR 0067), or ``None`` when it may.

        Only a provider whose own attempt ended on a resource limit is held back. A stop on the
        stage's own time budget is never repeated there (free memory says nothing about time and
        the approved spec has no raised budget). A kill is repeated in place when the stage has
        no other approved place (ADR 0058), and otherwise only if that provider's free memory
        is shown to exceed the limit it hit: the limit from the run receipt of the attempt that
        ran there, else the worker's reported container limit; the free memory from the
        worker's fresh report. Unknown is not enough. The memory gate covers every code in
        ``infra_exit_codes``: control cannot tell an out-of-memory kill from another one.
        Both figures are the worker's own claims, never verified."""
        if not attempts or attempts[-1]["failure_class"] not in RESOURCE_LIMIT_CLASSES:
            return None
        base = ctx.spec.stage(key)
        hit = next(
            (
                a
                for a in reversed(attempts)
                if (a["provider_id"] or base.provider) == provider_id
                and a["failure_class"] in RESOURCE_LIMIT_CLASSES
            ),
            None,
        )
        if hit is None:
            return None
        if hit["failure_class"] == INFRA_RESOURCE_LIMIT:
            return {"blocked_by": "time_budget_not_raisable", "provider": provider_id}
        if not base.has_candidates:
            return None
        stage = self._on_candidate(base, provider_id)
        try:
            provider = self._provider(stage)
        except KeyError:
            return {"blocked_by": "provider_unregistered", "provider": provider_id}
        report = None
        hook = getattr(provider, "memory_report", None)
        if hook is not None:
            report = hook(self, ctx, stage)
        free, container = (None, None) if report is None else report
        limit = None
        if hit["operation_id"] is not None:
            receipt = self._one(
                "SELECT receipt_payload_json FROM execution_run_receipts WHERE operation_id=?",
                (hit["operation_id"],),
            )
            if receipt is not None:
                value = json.loads(receipt["receipt_payload_json"]).get("memory_bytes")
                limit = value if type(value) is int else None
        if limit is None:
            limit = container
        if free is not None and limit is not None and free > limit:
            return None
        return {
            "blocked_by": "memory_not_shown_sufficient",
            "provider": provider_id,
            "free_memory_bytes": free,
            "limit_bytes": limit,
        }

    def _resource_limit_ended(self, ctx: _Ctx, key: str, attempts: list[dict[str, Any]]) -> bool:
        """The stage's only place just stopped it on its time budget: record why and end the
        stage (bounded, never a silent loop)."""
        base = ctx.spec.stage(key)
        blocked = self._resource_limit_retry_blocked(ctx, key, attempts, base.provider)
        self.emit_once(
            ctx,
            "campaign.stage_resource_limit_no_provider",
            {"stage_key": key, "after_attempt": attempts[-1]["attempt"]},
            {"reason": attempts[-1]["failure_class"], **(blocked or {})},
        )
        return self._stage_failed(ctx, key, "resource_limit_no_provider")

    def _reserve(self, ctx: _Ctx, key: str) -> bool:
        if self._reservation_held_back(ctx, key):
            return False
        attempts = self._attempts(ctx, key)
        if (
            attempts
            and not ctx.spec.stage(key).has_candidates
            and self._resource_limit_retry_blocked(ctx, key, attempts, ctx.spec.stage(key).provider)
            is not None
        ):
            return self._resource_limit_ended(ctx, key, attempts)
        # Placed already (ADR 0060; an infrastructure retry's reroute too, ADR 0058).
        spec_stage = self._spec_stage(ctx, key)
        target = spec_stage.provider
        refused = self._inputs_refused(ctx, key)
        if refused is not None:
            return refused
        hold = spec_stage.max_exposure_cents
        if (
            attempts
            and is_infra_class(attempts[-1]["failure_class"])
            and attempts[-1]["failure_class"] not in STARTUP_POOL_CLASSES
        ):
            # ADR 0300: a startup-pool class spends no infra retry, so it is no infra retry.
            self.emit_once(
                ctx,
                "campaign.stage_infra_retry",
                {"stage_key": key, "after_attempt": attempts[-1]["attempt"]},
                {
                    "reason": attempts[-1]["failure_class"],
                    "infra_retries_used": infra_attempts(attempts),
                    "infra_retries_max": spec_stage.retry.infra_retries,
                    "provider": target,
                    "rerouted": target != (attempts[-1]["provider_id"] or spec_stage.provider),
                    **retry_reason(IN_PLACE_RETRY),
                },
            )
        try:
            return self._reserve_hold(
                ctx, key, hold, spec_stage.provider, self._narrow_exposure(ctx, key)
            )
        except _ExposureBlocked:
            # An attempt with unresolved provider exposure blocks new positive holds. The stage
            # waits; ADR 0234 counts it as waiting, so a campaign whose other stages are held on
            # an unknown outcome blocks (with its clock) instead of idling as running.
            self._reserve_waiting.setdefault(ctx.campaign["id"], set()).add(key)
            self.emit_once(
                ctx,
                "campaign.stage_waiting_exposure",
                {"stage_key": key},
                {"hold_cents": hold},
            )
            return False

    def _inputs_refused(self, ctx: _Ctx, key: str, *, record: bool = True) -> bool | None:
        """ADR 0040 at reservation: nothing is held for a stage whose inputs the provider
        instance is not trusted to receive (a 409-class refusal naming provider and worker),
        nor (ADR 0113) for labels it may not receive. None means admitted; otherwise the stage
        failed as ``input_not_admitted`` (True). ``record`` records the labels as checked."""
        spec_stage = self._spec_stage(ctx, key)
        target = spec_stage.provider
        try:
            with self.store.runner_connection() as connection:
                checked = CampaignStore.check_stage_inputs(
                    connection,
                    spec_stage,
                    self._provider(spec_stage),
                    approval_digest=(ctx.approval or {}).get("trust_policy_digest"),
                    spec=ctx.spec,
                    scope=(ctx.campaign["org_id"], ctx.campaign["project_id"]),
                )
                if (
                    record
                    and checked is not None
                    and (
                        checked != {"unlabelled"}
                        or provider_trust.current_policy(connection).lists_license_labels(target)
                    )
                ):
                    # The labels as checked at dispatch, for the receipt (a later label add
                    # never rewrites what this stage was admitted with).
                    self._emit_once_in(
                        connection,
                        ctx,
                        "campaign.stage_license_checked",
                        {"stage_key": key, "provider": target},
                        {"labels": sorted(checked)},
                    )
        except LicenseRefused as error:
            # ADR 0113: a provider's licence-label restriction (tightened after approval, or a
            # label added since) refuses the inputs; on the record, nothing held.
            self.emit_once(
                ctx,
                "campaign.stage_license_refused",
                {"stage_key": key},
                {"provider": target, "labels": list(error.labels), "reason": str(error)[:300]},
            )
            return self._stage_failed(ctx, key, "input_not_admitted")
        except Conflict:
            return self._stage_failed(ctx, key, "input_not_admitted")
        return None

    def _narrow_exposure(self, ctx: _Ctx, key: str) -> bool:
        """Whether only unresolved provider exposure (a charge owed or unknown) holds the
        stage's new positive hold back, not a sibling merely running inside its own hold: a
        free retry (ADR 0208), or any stage of a campaign that opted into parallel stages.
        Each running sibling's hold stays inside ``held_cents``, so the campaign cap still
        covers it; a provider without the narrow probe keeps the whole gate (fail closed)."""
        return ctx.spec.parallel or self._free_retry(ctx, key)

    def _free_retry(self, ctx: _Ctx, key: str) -> bool:
        """True when the stage's next attempt is a retry of a failure that cost nothing: the
        latest attempt ended for an infrastructure reason that keeps its own bound and settled
        at 0 cents. Such a retry is not an unresolved cost, so a healthy running sibling does
        not hold it back; ``awaiting_charge`` and ``unknown`` exposure still does."""
        attempts = self._attempts(ctx, key)
        if not attempts:
            return False
        latest = attempts[-1]
        return (
            latest["status"] == "failed_transient"
            and keeps_retry(latest["failure_class"])
            and latest["settled_cents"] == 0
        )

    @staticmethod
    def _provider_exposure(
        provider: Any, connection: sqlite3.Connection, campaign_id: str, free_retry: bool
    ) -> bool:
        """The provider's open exposure for a new positive hold. A free retry asks only about
        exposure whose cost is unresolved, when the provider can tell the difference; a provider
        that cannot keeps the whole gate (fail closed)."""
        narrow = getattr(provider, "unresolved_exposure_open", None) if free_retry else None
        if narrow is not None:
            return bool(narrow(connection, campaign_id))
        return bool(provider.exposure_open(connection, campaign_id))

    def _reserve_hold(
        self,
        ctx: _Ctx,
        key: str,
        hold: int,
        provider_id: str | None = None,
        free_retry: bool = False,
    ) -> bool:
        provider_id = provider_id or ctx.spec.stage(key).provider
        refused_event: dict[str, Any] | None = None
        with self.store.runner_connection() as connection:
            campaign = dict(
                connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                ).fetchone()
            )
            stage = connection.execute(
                "SELECT * FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
                (campaign["id"], key),
            ).fetchone()
            if stage["status"] in TERMINAL_STAGE or campaign["status"] != "running":
                return False
            # Checked in the hold's own transaction, so no exposure can open in between.
            if (
                hold > 0
                and any(
                    self._provider_exposure(provider, connection, campaign["id"], free_retry)
                    for provider in self._providers(ctx)
                )
                or (hold > 0 and self._dropped_provider_exposure(connection, ctx, campaign["id"]))
            ):
                raise _ExposureBlocked
            number = stage["attempts_used"] + 1
            over = (
                campaign["held_cents"] + campaign["settled_cents"] + hold
                > campaign["budget_cap_cents"]
            )
            # ADR 0234 (H-22): an unknown outcome is not a budget refusal. The reservation
            # waits (no attempt, nothing terminal) while it could matter: an unknown attempt
            # not yet held alone with its hold intact, unknown experiment exposure, or any
            # unknown attempt when the cap would be over (its settlement may free the room).
            # ``refused_budget`` stays for a real overrun, with every outcome known.
            waiting_on = self._reservation_unknown(connection, ctx, campaign, stage, over)
            if waiting_on is None and over and self._siblings_may_free(ctx, campaign):
                waiting_on = PARALLEL_BUDGET_WAIT
            if waiting_on is not None:
                self._reserve_waiting.setdefault(campaign["id"], set()).add(key)
                self._emit_once_in(
                    connection,
                    ctx,
                    isolation.RESERVATION_WAITING_EVENT,
                    {"stage_key": key, "attempt": number, "reason": waiting_on},
                    {"hold_cents": hold},
                )
                self._actions.append(f"reserve_waiting:{key}:{waiting_on}")
                return False
            now = _iso(self.now())
            attempt_id = "campaign_attempt_" + uuid.uuid4().hex
            unknown = False
            refused = over
            connection.execute(
                """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt,
                status, hold_cents, settled_cents, failure_class, revision, created_at, updated_at,
                provider_id) VALUES (?,?,?,?,?,?,?,?,1,?,?,?)""",
                (
                    attempt_id,
                    campaign["id"],
                    key,
                    number,
                    "refused_budget" if refused else "reserved",
                    hold,
                    0 if refused else None,
                    ("exposure_unknown" if unknown else "budget_refused") if refused else None,
                    now,
                    now,
                    provider_id,
                ),
            )
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (campaign["id"], key),
                status="refused_budget" if refused else "preparing",
                attempts_used=number,
            )
            if refused:
                if campaign["stop_reason"] is None:
                    connection.execute(
                        "UPDATE campaigns SET stop_reason=?, updated_at=? WHERE id=?",
                        (f"budget_refused:{key}", now, campaign["id"]),
                    )
                refused_event = {
                    "stage_key": key,
                    "attempt": number,
                    "hold_cents": hold,
                    "held_cents": campaign["held_cents"],
                    "settled_cents": campaign["settled_cents"],
                    "budget_cap_cents": campaign["budget_cap_cents"],
                    "reason": "exposure_unknown" if unknown else "budget_refused",
                }
                self.store.record_runner_event(
                    connection, campaign, "campaign.stage_refused", refused_event
                )
                self._record_attempt_origin(connection, attempt_id)
                self._record_stop_origin(connection, campaign)
            else:
                connection.execute(
                    "UPDATE campaigns SET held_cents=held_cents+? WHERE id=?",
                    (hold, campaign["id"]),
                )
                self._open_frame(connection, attempt_id)
        self._actions.append(f"{'refused' if refused_event else 'reserved'}:{key}:{number}")
        return not refused_event

    @staticmethod
    def _siblings_may_free(ctx: _Ctx, campaign: Mapping[str, Any]) -> bool:
        """A parallel campaign's reservation that the cap refuses only because other stages'
        in-flight holds fill it waits instead of being refused: each sibling settles at or
        below its hold, which may make room. Nothing is reserved past the cap; with no other
        hold left, the same refusal as always is recorded. Off for a campaign that did not opt
        in, so its refusal is exactly today's."""
        return ctx.spec.parallel and int(campaign["held_cents"]) > 0

    def _reservation_unknown(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        campaign: Mapping[str, Any],
        stage: Mapping[str, Any],
        over: bool,
    ) -> str | None:
        """Why a new reservation must wait on an unknown outcome (ADR 0234), or None.

        An unknown attempt keeps its hold inside ``held_cents``, so the campaign cap still bounds
        a new reservation beside it. Only a stage already held alone under ``continue`` (stage
        ``blocked_unknown``, attempt unsettled) is passed over; any other unknown attempt waits,
        fail closed."""
        if self._experiment_exposure_unknown(connection, campaign, stage):
            return "exposure_unknown"
        rows = connection.execute(
            """SELECT a.stage_key, a.settled_cents, s.status AS stage_status
            FROM campaign_stage_attempts a JOIN campaign_stages s
            ON s.campaign_id = a.campaign_id AND s.stage_key = a.stage_key
            WHERE a.campaign_id=? AND a.status='unknown'""",
            (campaign["id"],),
        ).fetchall()
        if not rows:
            return None
        if over:
            return "unknown_attempt_cap"
        for row in rows:
            if not (
                row["stage_status"] == "blocked_unknown"
                and row["settled_cents"] is None
                and isolation.isolates(ctx.spec, row["stage_key"])
            ):
                return "unknown_attempt"
        return None

    @staticmethod
    def _experiment_exposure_unknown(
        connection: sqlite3.Connection, campaign: Mapping[str, Any], stage: Mapping[str, Any]
    ) -> bool:
        """ADR 0038 section 3: unknown exposure on the stage's experiment budget blocks."""
        if stage["experiment_id"] is None:
            return False
        try:
            status = budget_status(
                connection,
                {"org_id": campaign["org_id"], "project_id": None},
                stage["experiment_id"],
            )
        except NotFound:
            return False
        return bool(status["exposure_unknown"])

    # -- stage outcomes -------------------------------------------------------------

    def _stage_succeeded(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        spec_stage = self._spec_stage(ctx, key)
        measured = {
            item["name"]: item["value"]
            for item in json.loads(attempt["measurements_json"] or "[]")
            if item.get("value") is not None
        }
        results = []
        triggered = None
        for rule in spec_stage.stop_when:
            observed = measured.get(rule.metric)
            if observed is None:
                outcome: Any = "not_recorded"
            else:
                outcome = bool(_COMPARE[rule.op](observed, rule.value))
            results.append(
                {
                    "metric": rule.metric,
                    "op": rule.op,
                    "value": rule.value,
                    "observed": observed,
                    "result": outcome,
                }
            )
            if outcome is True and triggered is None:
                triggered = f"stop_rule:{key}.{rule.metric}"
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=? AND status IN ('preparing','running')",
                (ctx.campaign["id"], key),
                status="succeeded",
                stop_results_json=json.dumps(results, sort_keys=True),
            )
            if spec_stage.holdout is not None:
                # ADR 0068: the claim records the scored values in the same transaction.
                closed = holdout.score_claim(
                    connection, ctx.campaign["id"], key, attempt, _iso(self.now())
                )
                if closed is not None:
                    self._holdout_event(
                        connection, ctx.campaign, closed, attempt=attempt["attempt"]
                    )
            if triggered is not None:
                connection.execute(
                    "UPDATE campaigns SET stop_reason=? WHERE id=? AND stop_reason IS NULL",
                    (triggered, ctx.campaign["id"]),
                )
                # A true stop rule winds the campaign down in the ``stopping`` state.
                moved = connection.execute(
                    "UPDATE campaigns SET status='stopping', updated_at=? "
                    "WHERE id=? AND status='running'",
                    (_iso(self.now()), ctx.campaign["id"]),
                ).rowcount
                if moved:
                    self.store.record_runner_event(
                        connection,
                        dict(
                            connection.execute(
                                "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                            ).fetchone()
                        ),
                        "campaign.stopping",
                        {"stop_reason": triggered, "stage_key": key},
                    )
        return True

    def _stage_failed(self, ctx: _Ctx, key: str, reason: str) -> bool:
        with self.store.runner_connection() as connection:
            self._mark_stage_failed(connection, ctx, key, reason)
        return True

    def _mark_stage_failed(
        self, connection: sqlite3.Connection, ctx: _Ctx, key: str, reason: str
    ) -> None:
        self._touch(
            connection,
            "campaign_stages",
            "campaign_id=? AND stage_key=? AND status NOT IN "
            "('failed','succeeded','blocked_unknown')",
            (ctx.campaign["id"], key),
            status="failed",
        )
        self._record_stage_failure(connection, ctx, key, reason)

    def _record_stage_failure(
        self, connection: sqlite3.Connection, ctx: _Ctx, key: str, reason: str
    ) -> None:
        """What a stage's failure does to the rest of the campaign (ADR 0234), in the caller's
        transaction. ``stop``: the fail-fast stop reason of ADR 0038. ``continue``: one
        ``campaign.stage_failed`` event naming the dependants; they are skipped by their own
        dead input, and every other stage keeps running."""
        if not isolation.isolates(ctx.spec, key):
            connection.execute(
                "UPDATE campaigns SET stop_reason=? WHERE id=? AND stop_reason IS NULL",
                (f"stage_failed:{key}:{reason}"[:300], ctx.campaign["id"]),
            )
            self._record_stop_origin(connection, ctx.campaign)
            return
        seen = connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.stage_key')=?""",
            (ctx.campaign["project_id"], isolation.STAGE_FAILED_EVENT, ctx.campaign["id"], key),
        ).fetchone()
        if seen is not None:
            return
        self.store.record_runner_event(
            connection,
            ctx.campaign,
            isolation.STAGE_FAILED_EVENT,
            {
                "stage_key": key,
                "reason": reason[:300],
                "on_stage_failure": isolation.CONTINUE,
                "dependants": isolation.dependants(ctx.spec, key)[:64],
            },
        )

    def _stage_unknown(self, ctx: _Ctx, key: str, reason: str | None = None) -> bool:
        with self.store.runner_connection() as connection:
            self._mark_stage_unknown(connection, ctx, key, reason)
        self._actions.append(f"blocked:{key}")
        return False

    def _mark_stage_unknown(
        self, connection: sqlite3.Connection, ctx: _Ctx, key: str, reason: str | None
    ) -> None:
        """The stage ``blocked_unknown`` and the campaign blocked, in the caller's transaction.

        ADR 0234: under ``continue`` only the stage (and, by their unproven input, its
        dependants) is held while another stage can still move; the campaign blocks once
        nothing else can (here, or after a later pass in ``_block_if_only_held``)."""
        was = connection.execute(
            "SELECT status FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
            (ctx.campaign["id"], key),
        ).fetchone()
        self._touch(
            connection,
            "campaign_stages",
            "campaign_id=? AND stage_key=?",
            (ctx.campaign["id"], key),
            status="blocked_unknown",
        )
        isolated = isolation.isolates(ctx.spec, key)
        if isolated:
            current = connection.execute(
                "SELECT status FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            statuses = self._stage_statuses(connection, ctx)
            waiting = self._reserve_waiting.get(ctx.campaign["id"], set())
            if current["status"] in FORWARD_LEGAL_STATUSES and isolation.progress_possible(
                ctx.spec, statuses, waiting
            ):
                if was is None or was["status"] != "blocked_unknown":
                    self.store.record_runner_event(
                        connection,
                        ctx.campaign,
                        isolation.STAGE_HELD_EVENT,
                        {
                            "stage_key": key,
                            "on_stage_failure": isolation.CONTINUE,
                            "dependants": isolation.dependants(ctx.spec, key)[:64],
                            **({"reason": reason[:300]} if reason else {}),
                        },
                    )
                return
        self._block_on_unknown(connection, ctx, key, reason, needs_operator=isolated)

    def _block_on_unknown(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        key: str,
        reason: str | None,
        *,
        needs_operator: bool,
    ) -> None:
        """Block the campaign on ``key``'s unknown outcome, once, with one event. Under
        ``continue`` the event names the needs-operator reason and the bound the stuck
        detector reports it after (ADR 0234)."""
        # ADR 0216: a cancelling campaign is never blocked; its cancel finishes at the hold.
        updated = connection.execute(
            """UPDATE campaigns SET status='blocked', updated_at=?
            WHERE id=? AND status IN ('running','stopping')""",
            (_iso(self.now()), ctx.campaign["id"]),
        )
        if updated.rowcount:
            extra: dict[str, Any] = {}
            if needs_operator:
                extra = {
                    "needs_operator": isolation.UNKNOWN_HOLDS_REST_PREFIX + key,
                    "held_stages": sorted(
                        isolation.held(ctx.spec, self._stage_statuses(connection, ctx))
                    )[:64],
                    "bound_seconds": isolation.BLOCKED_BOUND_SECONDS,
                }
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.blocked",
                {"stage_key": key, **({"reason": reason} if reason else {}), **extra},
            )
            self._free_campaign_releases(connection, ctx.campaign["id"], "campaign_blocked")

    def _stage_statuses(self, connection: sqlite3.Connection, ctx: _Ctx) -> dict[str, str]:
        return {
            row["stage_key"]: row["status"]
            for row in connection.execute(
                "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?",
                (ctx.campaign["id"],),
            )
        }

    def _block_if_only_held(self, ctx: _Ctx) -> None:
        """ADR 0234: after a pass, a campaign whose stages that are left all wait on an
        unknown outcome (held, or a reservation waiting on one) blocks as before."""
        with self.store.runner_connection() as connection:
            current = connection.execute(
                "SELECT status FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            if current is None or current["status"] not in FORWARD_LEGAL_STATUSES:
                return
            statuses = self._stage_statuses(connection, ctx)
            holders = sorted(k for k, v in statuses.items() if v == "blocked_unknown")
            waiting = self._reserve_waiting.get(ctx.campaign["id"], set())
            if not holders and not waiting:
                return
            if isolation.progress_possible(ctx.spec, statuses, waiting):
                return
            if not holders:
                # Every stage that is left waits on an unknown attempt not yet held (its stage
                # is still being driven); the next pass holds it, so nothing blocks yet.
                return
            self._hold_lease(connection)
            self._block_on_unknown(connection, ctx, holders[0], None, needs_operator=True)
        self._actions.append(f"blocked:{holders[0]}")

    def _attempt_failed(
        self, ctx: _Ctx, key: str, attempt: dict[str, Any], failure_class: str, detail: str
    ) -> None:
        """Permanent failure; the hold is released only when no grant could still run."""
        detail = detail[:500]
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND status NOT IN ('succeeded','failed_permanent','cancelled')",
                (attempt["id"],),
                status="failed_permanent",
                failure_class=failure_class
                if failure_class in _FAILURE_CLASSES
                else refusal_class(failure_class),
                failure_detail=detail,
            )
            if attempt["grant_id"] is None:
                self._settle(connection, attempt["id"], 0, "unclaimed_zero")
        self._actions.append(f"failed:{key}:{attempt['attempt']}:{failure_class}")

    def _cancel_unstarted(self, ctx: _Ctx, attempt: dict[str, Any]) -> None:
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND grant_id IS NULL AND status='reserved'",
                (attempt["id"],),
                status="cancelled",
                failure_class="cancelled",
            )
            self._settle(connection, attempt["id"], 0, "unclaimed_zero")

    # -- stage preparation ----------------------------------------------------------

    def _advance_attempt(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        if stage["prep_phase"] != "experiment_ready":
            return self._prep(ctx, stage, spec_stage, attempt)
        provider = self._provider(spec_stage)

        def observe(ctx_, stage_, spec_stage_, attempt_):
            return provider.advance(self, ctx_, stage_, attempt_)

        handler = {
            "reserved": self._do_reserved,
            "granted": self._do_admit,
            "admitted": observe,
            "running": observe,
            "exited": self._do_collect,
            "collected": self._do_resolve,
            "resolved": self._do_evidence,
            "measured": self._do_reconcile,
            "reconciled": self._do_conclude,
        }[attempt["status"]]
        return handler(ctx, stage, spec_stage, attempt)

    def _task_row(self, task_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT id, revision, current_plan_digest FROM tasks WHERE id=?", (task_id,)
        )
        assert row is not None
        return row

    def _prep(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        campaign = ctx.campaign
        project = campaign["project_id"]
        hold = spec_stage.max_exposure_cents
        phase = stage["prep_phase"]
        title = f"{ctx.spec.name}/{key}"[:200]
        purpose = f"Campaign {campaign['id']} stage {key} (ADR 0038)"
        # Every attempt, scientific, infrastructure (ADR 0058) or class fallback (ADR 0060
        # addendum), holds its own exposure; the stage's own exposure is the per-run cap every
        # candidate fits under (ADR 0060).
        budget = min(
            ctx.spec.stage(key).max_exposure_cents * spec_stage.retry.hold_attempts,
            EXPERIMENT_CEILING_CENTS,
        )

        if phase == "none":
            result = self._step(
                ctx,
                key,
                None,
                "create_task",
                0,
                lambda: (
                    {"project_id": project},
                    {
                        "title": title,
                        "purpose": purpose,
                        "budget_cents": budget,
                        "max_duration_seconds": spec_stage.max_duration_seconds,
                    },
                ),
            )
            self._set_stage(
                ctx,
                key,
                task_id=result.response["id"],
                task_revision=result.response["revision"],
                plan_digest=result.response["current_plan_digest"],
                prep_phase="task_created",
            )
            return True
        if phase == "task_created":
            return self._prep_input(ctx, stage, spec_stage, attempt)
        task = self._task_row(stage["task_id"])
        if phase == "input_ready":
            result = self._step(
                ctx,
                key,
                None,
                "revise_plan",
                0,
                lambda: (
                    {"task_id": stage["task_id"]},
                    {
                        "expected_revision": task["revision"],
                        "title": title,
                        "purpose": purpose,
                        "budget_cents": budget,
                        "max_duration_seconds": spec_stage.max_duration_seconds,
                        "execution_spec": self._provider(spec_stage).execution_spec(
                            spec_stage, stage["input_snapshot_digest"]
                        ),
                    },
                ),
            )
            self._set_stage(
                ctx,
                key,
                task_revision=result.response.get("revision"),
                plan_digest=result.response.get("current_plan_digest")
                or result.response.get("plan_digest"),
                prep_phase="planned",
            )
            return True
        if phase == "planned":
            result = self._step(
                ctx,
                key,
                None,
                "approve_task",
                0,
                lambda: (
                    {"task_id": stage["task_id"]},
                    {
                        # The plan this runner revised, not a fresh read: an interleaved
                        # human revision must conflict rather than be approved by delegation.
                        "expected_revision": stage["task_revision"],
                        "expected_plan_digest": stage["plan_digest"],
                    },
                ),
            )
            self._set_stage(
                ctx,
                key,
                task_revision=result.response.get("revision", stage["task_revision"]),
                prep_phase="task_approved",
            )
            return True
        if phase == "task_approved":
            if stage["experiment_id"] is None:
                return self._prep_experiment(ctx, stage, spec_stage, task)
            # Optional provider hook: scaffolding that needs the experiment and its input
            # (False after it ran a step, so the next loop re-derives).
            ready = getattr(self._provider(spec_stage), "experiment_ready", None)
            if ready is not None and not ready(self, ctx, stage, spec_stage):
                return True
            if hold > 0:
                assert ctx.approval is not None
                self._step(
                    ctx,
                    key,
                    None,
                    "authorize_budget",
                    0,
                    lambda: (
                        {"experiment_id": stage["experiment_id"]},
                        {
                            "expected_revision": 0,
                            "ceiling_cents": budget,
                            "expires_at": ctx.approval["expires_at"],
                            "evidence_digest": ctx.campaign["spec_digest"],
                            "source_reference": f"campaign:{campaign['id']}/{key}"[:256],
                            "prior_settled_cents": 0,
                            "prior_pending_cents": 0,
                            "ancillary_cents": 0,
                            "shutdown_cents": 0,
                        },
                    ),
                )
            self._set_stage(ctx, key, prep_phase="experiment_ready")
            return True
        raise _Waiting

    def _prep_experiment(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, task: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        metadata = {"campaign_id": ctx.campaign["id"], "stage_key": key, "single_arm": True}
        # The stage exactly as submitted (v1 digests are unchanged by normalization).
        submitted = json.loads(ctx.campaign["spec_json"])["stages"]
        method_digest = canonical_digest(next(s for s in submitted if s["key"] == key))

        def variant(kind: str) -> dict[str, Any]:
            return {
                "kind": kind,
                "name": f"{key}-{kind}",
                "method_digest": method_digest,
                "input_digest": stage["input_snapshot_digest"],
                "metadata": metadata,
                "execution_task_id": stage["task_id"],
                "execution_plan_digest": task["current_plan_digest"],
            }

        result = self._step(
            ctx,
            key,
            None,
            "create_experiment",
            0,
            lambda: (
                {"project_id": ctx.campaign["project_id"]},
                {
                    "goal": f"Operational run of campaign {ctx.campaign['id']} stage {key}.",
                    "success_criterion": "The declared stage runs to a confirmed exit with a "
                    "run receipt; no scientific claim is made (ADR 0038).",
                    "protocol": "Single-arm stage: baseline and intervention reference the "
                    "same approved task plan. Not a comparison.",
                    "variants": [variant("baseline"), variant("intervention")],
                },
            ),
        )
        variants = result.response["design"]["variants"]
        baseline = next(item for item in variants if item["kind"] == "baseline")
        self._set_stage(
            ctx,
            key,
            experiment_id=result.response["id"],
            variant_id=baseline["id"],
            design_revision=result.response["current_design_revision"],
            variant_revision=baseline["revision"],
        )
        return True

    def _snapshot_entries(self, snapshot_id: str) -> list[dict[str, Any]]:
        row = self._one("SELECT manifest_json FROM source_snapshots WHERE id=?", (snapshot_id,))
        assert row is not None
        return list(json.loads(row["manifest_json"])["entries"])

    def _upstream_manifest(self, ctx: _Ctx, stage_key: str) -> dict[str, Any]:
        row = self._one(
            """SELECT a.manifest_id, m.manifest_digest, m.artifacts_json
            FROM campaign_stage_attempts a JOIN artifact_manifests m ON m.id=a.manifest_id
            WHERE a.campaign_id=? AND a.stage_key=? AND a.status='succeeded'
            ORDER BY a.attempt DESC LIMIT 1""",
            (ctx.campaign["id"], stage_key),
        )
        if row is None:
            raise StepFailed(
                "compose_snapshot", "step_refused_record_missing", "upstream output is missing"
            )
        return row

    def _recorded_class(self, ctx: _Ctx, key: str, snapshot_id: str) -> str:
        """Most restrictive of the spec's derived class and the platform's recorded class."""
        declared = stage_input_class(ctx.spec, key)
        with self.store.runner_connection() as connection:
            recorded = CampaignStore.recorded_snapshot_class(connection, snapshot_id)
        return "private_derived" if "private_derived" in (declared, recorded) else "public"

    @staticmethod
    def _public_entries(item: Any) -> list[IoEntry]:
        """Index entries for a pinned public artifact (ADR 0097): the pinned digest of each file
        and its declared size bound (the provider fetches; the control plane never sees bytes)."""
        return [
            IoEntry(
                name=f"{item.name}/{name}",
                kind="other",
                sha256=sha256,
                size_bytes=max_bytes,
                data_class="public",
                path=name,
            )
            for name, _url, sha256, max_bytes in item.public_files
        ]

    def _input_entries(
        self, ctx: _Ctx, spec_stage: NormalStage, input_snapshot_id: str | None
    ) -> list[IoEntry]:
        """Index entries for every resolved input, with the platform's recorded classes."""
        project = ctx.campaign["project_id"]
        entries: list[IoEntry] = []
        for item in sorted(spec_stage.inputs, key=lambda i: i.name):
            if item.kind == "public_artifact":
                entries.extend(self._public_entries(item))
            elif item.kind == "snapshot":
                with self.store.runner_connection() as connection:
                    recorded = CampaignStore.recorded_snapshot_class(connection, item.snapshot_id)
                size = sum(int(e["size"]) for e in self._snapshot_entries(item.snapshot_id))
                entries.append(
                    IoEntry(
                        name=item.name,
                        kind="dataset",
                        sha256=item.digest,
                        size_bytes=size,
                        data_class=recorded,
                        snapshot_id=item.snapshot_id,
                        lineage_node_id=self._node_for(project, item.digest),
                    )
                )
            elif item.kind == "stage":
                manifest = self._upstream_manifest(ctx, item.stage)
                listed = {e["relative_path"]: e for e in json.loads(manifest["artifacts_json"])}
                for path in sorted(item.paths):
                    entries.append(
                        IoEntry(
                            name=f"{item.name}/{path}",
                            kind="other",
                            sha256=listed[path]["sha256"],
                            size_bytes=int(listed[path]["size"]),
                            data_class="private_derived",
                            manifest_id=manifest["manifest_id"],
                            path=path,
                            lineage_node_id=self._node_for(project, listed[path]["sha256"]),
                        )
                    )
            elif item.kind == "artifact_folder":
                # ADR 0209: one entry per pinned file, named like a stage input's files.
                for resolved in self._resolve_artifact_folder(ctx, item):
                    entries.append(
                        IoEntry(
                            name=f"{item.name}/{resolved.path}",
                            kind=resolved.kind,
                            media_type=resolved.media_type,
                            sha256=resolved.sha256,
                            size_bytes=resolved.size_bytes,
                            data_class=resolved.data_class,
                            manifest_id=resolved.manifest_id,
                            path=resolved.path,
                            lineage_node_id=resolved.lineage_node_id,
                        )
                    )
            elif item.kind == "artifact":
                resolved = self._resolve_artifact(ctx, item)
                entries.append(
                    IoEntry(
                        name=item.name,
                        kind=resolved.kind,
                        media_type=resolved.media_type,
                        sha256=resolved.sha256,
                        size_bytes=resolved.size_bytes,
                        data_class=resolved.data_class,
                        manifest_id=resolved.manifest_id,
                        path=resolved.path,
                        lineage_node_id=resolved.lineage_node_id,
                    )
                )
        with self.store.runner_connection() as connection:
            checkpoint = composed_checkpoint(
                connection, ctx.campaign, spec_stage.key, input_snapshot_id
            )
        if checkpoint is not None:
            # ADR 0197: the interrupted attempt's checkpoint is part of this attempt's snapshot.
            entries.append(
                IoEntry(
                    name=f"{checkpoint.name}/{checkpoint.path}",
                    kind="other",
                    sha256=checkpoint.digest,
                    size_bytes=checkpoint.bytes,
                    data_class=checkpoint.data_class,
                    manifest_id=checkpoint.manifest_id,
                    path=checkpoint.path,
                    lineage_node_id=self._node_for(project, checkpoint.digest),
                )
            )
        return entries

    def _resolve_artifact(self, ctx: _Ctx, item: Any) -> Any:
        try:
            with self.store.runner_connection() as connection:
                return resolve_artifact(connection, ctx.campaign, item)
        except Conflict as error:
            raise StepFailed(
                "compose_snapshot", "step_refused_input_unavailable", str(error)[:300]
            ) from None

    def _resolve_artifact_folder(self, ctx: _Ctx, item: Any) -> list[Any]:
        try:
            with self.store.runner_connection() as connection:
                return resolve_artifact_folder(connection, ctx.campaign, item)
        except Conflict as error:
            raise StepFailed(
                "compose_snapshot", "step_refused_input_unavailable", str(error)[:300]
            ) from None

    def _input_refused(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        snapshot_id: str,
        digest: str,
        data_class: str,
        reason: str,
        worker: str | None,
    ) -> bool:
        """No release is ever issued for an input the provider instance may not receive."""
        self._set_stage(
            ctx,
            key,
            input_snapshot_id=snapshot_id,
            input_snapshot_digest=digest,
            input_data_class=data_class,
        )
        for attempt in self._attempts(ctx, key):
            if attempt["status"] == "reserved" and attempt["grant_id"] is None:
                self._cancel_unstarted(ctx, attempt)
        self.emit_once(
            ctx,
            "campaign.stage_input_refused",
            {"stage_key": key},
            {
                "provider_id": spec_stage.provider,
                "worker_principal_id": worker,
                "reason": reason[:300],
            },
        )
        self._stage_failed(ctx, key, "input_not_admitted")
        return True

    def _bind_stage_outputs(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage
    ) -> tuple[late_bound.ResolvedStageInput, ...] | None:
        """ADR 0140: bind every in-campaign stage-output input to its recorded digest when the
        stage starts, re-check routing for the resolved artifacts and record the binding (the
        lineage edge the receipt shows) in the same transaction. A refusal is a closed code: the
        stage fails, nothing unstarted stays reserved, and None is returned."""
        key = stage["stage_key"]
        worker = self._provider(spec_stage).grant_request(self, ctx, spec_stage).worker_principal_id
        try:
            with self.store.runner_connection() as connection:
                earlier = late_bound.bound_inputs(connection, ctx.campaign, key)
                resolved = late_bound.resolve_stage_inputs(
                    connection,
                    ctx.campaign["id"],
                    spec_stage,
                    org_id=ctx.campaign["org_id"],
                    project_id=ctx.campaign["project_id"],
                    expected={(item.name, item.output): item.digest for item in earlier},
                )
                late_bound.check_resolved_routing(
                    connection,
                    spec_stage,
                    resolved,
                    worker=worker,
                    approval_digest=(ctx.approval or {}).get("trust_policy_digest"),
                )
                self._emit_once_in(
                    connection,
                    ctx,
                    late_bound.BOUND_EVENT,
                    {"stage_key": key},
                    {"provider": spec_stage.provider, **late_bound.launch_payload(resolved)},
                )
        except late_bound.LateBindRefused as error:
            for attempt in self._attempts(ctx, key):
                if attempt["status"] == "reserved" and attempt["grant_id"] is None:
                    self._cancel_unstarted(ctx, attempt)
            self.emit_once(
                ctx,
                late_bound.REFUSED_EVENT,
                {"stage_key": key},
                {
                    "code": error.code,
                    "input": error.input_name,
                    "source_stage": error.source_stage,
                    "provider": spec_stage.provider,
                    "worker_principal_id": worker,
                    "reason": error.detail,
                },
            )
            self._stage_failed(ctx, key, f"late_bind_refused:{error.code}")
            return None
        return resolved

    def _input_ready(
        self,
        ctx: _Ctx,
        stage: dict[str, Any],
        spec_stage: NormalStage,
        snapshot_id: str,
        digest: str,
        attempt: dict[str, Any] | None = None,
    ) -> bool:
        key = stage["stage_key"]
        data_class = self._recorded_class(ctx, key, snapshot_id)
        provider = self._provider(spec_stage)
        worker = provider.grant_request(self, ctx, spec_stage).worker_principal_id
        narrowed = frozenset(spec_stage.send_classes) if spec_stage.send_classes else None
        try:
            with self.store.runner_connection() as connection:
                admitted = provider_trust.provider_admits(
                    connection,
                    spec_stage.provider,
                    worker,
                    snapshot_id,
                    narrowed,
                    (ctx.approval or {}).get("trust_policy_digest"),
                )
        except DataClassRefused as error:
            return self._input_refused(
                ctx, key, spec_stage, snapshot_id, digest, data_class, str(error), worker
            )
        entries = self._input_entries(ctx, spec_stage, snapshot_id)
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
                input_snapshot_id=snapshot_id,
                input_snapshot_digest=digest,
                input_data_class=data_class,
                prep_phase="input_ready",
            )
            if attempt is not None:
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt["id"],),
                    provider_id=spec_stage.provider,
                    trust_policy_digest=admitted.policy_digest,
                    admission_basis=admitted.basis,
                )
            write_io(
                connection,
                ctx.campaign,
                key,
                None if attempt is None else attempt["id"],
                "input",
                entries,
                _iso(self.now()),
            )
        return True

    def _input_ready_public(
        self,
        ctx: _Ctx,
        stage: dict[str, Any],
        spec_stage: NormalStage,
        attempt: dict[str, Any] | None,
    ) -> bool:
        """A stage whose only inputs are pinned public artifacts (ADR 0097): nothing to compose,
        admit or release; the provider fetches them. The stage records no snapshot, a digest of
        the pinned sources and the ``public`` class."""
        key = stage["stage_key"]
        entries = self._input_entries(ctx, spec_stage, None)
        digest = canonical_digest(
            [[e.name, e.sha256, e.size_bytes] for e in sorted(entries, key=lambda e: e.name)]
        )
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
                input_snapshot_id=None,
                input_snapshot_digest=digest,
                input_data_class="public",
                prep_phase="input_ready",
            )
            if attempt is not None:
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt["id"],),
                    provider_id=spec_stage.provider,
                    trust_policy_digest=provider_trust.current_policy(connection).digest,
                    admission_basis="public_only",
                )
            write_io(
                connection,
                ctx.campaign,
                key,
                None if attempt is None else attempt["id"],
                "input",
                entries,
                _iso(self.now()),
            )
        return True

    def _stamp_public(
        self, ctx: _Ctx, key: str, spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> None:
        entries = self._input_entries(ctx, spec_stage, None)
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                provider_id=spec_stage.provider,
                trust_policy_digest=provider_trust.current_policy(connection).digest,
                admission_basis="public_only",
            )
            write_io(
                connection, ctx.campaign, key, attempt["id"], "input", entries, _iso(self.now())
            )
        return None

    def _prep_input(
        self,
        ctx: _Ctx,
        stage: dict[str, Any],
        spec_stage: NormalStage,
        attempt: dict[str, Any] | None = None,
    ) -> bool:
        custody = custody_inputs(spec_stage)
        if not custody:
            return self._input_ready_public(ctx, stage, spec_stage, attempt)
        pinned: dict[tuple[str, str], str] = {}
        if any(item.kind == "stage" for item in custody):
            bound = self._bind_stage_outputs(ctx, stage, spec_stage)
            if bound is None:
                return True
            pinned = {(item.name, item.path): item.digest for item in bound}
        if not needs_composition(spec_stage):
            source = custody[0]
            return self._input_ready(
                ctx, stage, spec_stage, source.snapshot_id, source.digest, attempt
            )

        build = self._compose_build(ctx, custody, pinned)

        result = self._step(ctx, stage["stage_key"], None, "compose_snapshot", 0, build)
        return self._input_ready(
            ctx, stage, spec_stage, result.response["id"], result.response["digest"], attempt
        )

    def _manifest_digest(self, manifest_id: str | None) -> str:
        row = self._one("SELECT manifest_digest FROM artifact_manifests WHERE id=?", (manifest_id,))
        if row is None:
            raise StepFailed(
                "compose_snapshot", "step_refused_record_missing", "checkpoint manifest is missing"
            )
        return row["manifest_digest"]

    def _compose_for_retry(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> dict[str, Any]:
        """ADR 0197: the stage row for a retry attempt, its input snapshot composed with the
        checkpoint the immediately preceding interrupted attempt left in custody.

        A retry with no such checkpoint gets the base composition: unchanged when no attempt
        ever carried one, restored (the first composition replays) when an earlier retry did.
        The checkpoint rides as one more manifest source under its declared output name, bound
        by the digest recorded when it was salvaged."""
        key = stage["stage_key"]
        custody = custody_inputs(spec_stage)
        if not custody:
            return stage
        with self.store.runner_connection() as connection:
            found = retry_checkpoint_from(connection, ctx.campaign, key, image=spec_stage.image)
            refused = (
                None
                if found is not None
                else refused_checkpoint(connection, ctx.campaign, key, spec_stage.image)
            )
            composed_before = ever_composed(connection, ctx.campaign, key)
            bound = late_bound.bound_inputs(connection, ctx.campaign, key)
        checkpoint = None if found is None else found[0]
        if refused is not None:
            with self.store.runner_connection() as connection:
                self._emit_once_in(
                    connection,
                    ctx,
                    REFUSED_EVENT,
                    {"stage_key": key, "attempt": attempt["attempt"]},
                    {"reason": refused[0], "digest": refused[1], "from_attempt": refused[2]},
                )
        if checkpoint is None and not composed_before:
            return stage
        pinned = {(item.name, item.path): item.digest for item in bound}
        if checkpoint is None and not needs_composition(spec_stage):
            snapshot_id, digest = custody[0].snapshot_id, custody[0].digest
        else:
            if checkpoint is not None:
                # Composition reads released custody only: release the interrupted attempt's
                # manifest under the same spec pre-approval a collected attempt gets. That is
                # custody, not acceptance: its verdict stays failed and only the checkpoint
                # path is composed.
                self._release_manifest(ctx, key, found[1], checkpoint.manifest_id)
            result = self._step(
                ctx,
                key,
                None if checkpoint is None else attempt["attempt"],
                "compose_snapshot",
                0,
                self._compose_build(ctx, custody, pinned, checkpoint),
            )
            snapshot_id, digest = result.response["id"], result.response["digest"]
        data_class = self._recorded_class(ctx, key, snapshot_id)
        with self.store.runner_connection() as connection:
            if checkpoint is not None:
                self._emit_once_in(
                    connection,
                    ctx,
                    COMPOSED_EVENT,
                    {"stage_key": key, "attempt": attempt["attempt"]},
                    {
                        "snapshot_id": snapshot_id,
                        "snapshot_digest": digest,
                        "input": checkpoint.to_json(),
                        "from_attempt": found[1],
                        "checkpoint_digest": checkpoint.digest,
                    },
                )
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
                input_snapshot_id=snapshot_id,
                input_snapshot_digest=digest,
                input_data_class=data_class,
            )
        return self._stage_row(ctx, key)

    def _compose_build(
        self,
        ctx: _Ctx,
        custody: tuple[Any, ...],
        pinned: dict[tuple[str, str], str],
        checkpoint: late_bound.ResolvedStageInput | None = None,
    ) -> Callable[[], tuple[dict[str, str], dict[str, Any]]]:
        """The ``compose_snapshot`` request for a stage's custody inputs, plus (for a retry of an
        interrupted attempt, ADR 0197) the checkpoint that attempt left in custody, as one more
        manifest source under its declared output name."""

        def build() -> tuple[dict[str, str], dict[str, Any]]:
            sources: list[dict[str, Any]] = []
            entries: list[tuple[str, str, int, str]] = []
            for item in custody:
                if item.kind == "snapshot":
                    sources.append(
                        {
                            "name": item.name,
                            "kind": "snapshot",
                            "snapshot_id": item.snapshot_id,
                            "expected_digest": item.digest,
                        }
                    )
                    for entry in self._snapshot_entries(item.snapshot_id):
                        entries.append(
                            (
                                f"{item.name}/{entry['relative_path']}",
                                entry["sha256"],
                                entry["size"],
                                "imported_unverified",
                            )
                        )
                elif item.kind == "stage":
                    manifest = self._upstream_manifest(ctx, item.stage)
                    listed = {e["relative_path"]: e for e in json.loads(manifest["artifacts_json"])}
                    missing = [path for path in item.paths if path not in listed]
                    if missing:
                        raise StepFailed(
                            "compose_snapshot",
                            "step_refused_output_missing",
                            "declared output was not produced",
                        )
                    if any(listed[p]["sha256"] != pinned.get((item.name, p)) for p in item.paths):
                        # ADR 0140: composition uses exactly the digests bound at stage start.
                        raise StepFailed(
                            "compose_snapshot",
                            "step_refused_input_changed",
                            "late-bound input digest changed",
                        )
                    sources.append(
                        {
                            "name": item.name,
                            "kind": "manifest",
                            "manifest_id": manifest["manifest_id"],
                            "expected_manifest_digest": manifest["manifest_digest"],
                            "relative_paths": list(item.paths),
                        }
                    )
                    for path in item.paths:
                        entries.append(
                            (
                                f"{item.name}/{path}",
                                listed[path]["sha256"],
                                listed[path]["size"],
                                "imported_unverified",
                            )
                        )
                elif item.kind == "artifact_folder":
                    # ADR 0209: one manifest source under the input's name, every file at
                    # ``<name>/<declared path>``.
                    files = self._resolve_artifact_folder(ctx, item)
                    sources.append(
                        {
                            "name": item.name,
                            "kind": "manifest",
                            "manifest_id": files[0].manifest_id,
                            "expected_manifest_digest": files[0].manifest_digest,
                            "relative_paths": [resolved.path for resolved in files],
                        }
                    )
                    for resolved in files:
                        entries.append(
                            (
                                f"{item.name}/{resolved.path}",
                                resolved.sha256,
                                resolved.size_bytes,
                                "imported_unverified",
                            )
                        )
                elif item.kind == "artifact":
                    resolved = self._resolve_artifact(ctx, item)
                    sources.append(
                        {
                            "name": item.name,
                            "kind": "manifest",
                            "manifest_id": resolved.manifest_id,
                            "expected_manifest_digest": resolved.manifest_digest,
                            "relative_paths": [resolved.path],
                        }
                    )
                    entries.append(
                        (
                            f"{item.name}/{resolved.path}",
                            resolved.sha256,
                            resolved.size_bytes,
                            "imported_unverified",
                        )
                    )
            if checkpoint is not None:
                sources.append(
                    {
                        "name": checkpoint.name,
                        "kind": "manifest",
                        "manifest_id": checkpoint.manifest_id,
                        "expected_manifest_digest": self._manifest_digest(checkpoint.manifest_id),
                        "relative_paths": [checkpoint.path],
                    }
                )
                entries.append(
                    (
                        f"{checkpoint.name}/{checkpoint.path}",
                        checkpoint.digest,
                        checkpoint.bytes,
                        "imported_unverified",
                    )
                )
            digest = inventory_digest(composed_inventory(entries))
            return {"project_id": ctx.campaign["project_id"]}, {
                "sources": sources,
                "expected_snapshot_digest": digest,
            }

        return build

    # -- attempt lifecycle: authority -----------------------------------------------

    def _do_reserved(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        if attempt.get("trust_policy_digest") is None:
            # A retry: compose its input snapshot (with the interrupted predecessor's
            # checkpoint when one was salvaged), then re-check it under the setting in force now.
            stage = self._compose_for_retry(ctx, stage, spec_stage, attempt)
            refuse = getattr(self._provider(spec_stage), "retry_input_refusal", None)
            reason = None if refuse is None else refuse(self, ctx, stage, spec_stage)
            if reason:  # ADR 0211: a checkpoint that cannot fit, refused before any lease or hold
                raise StepFailed("compose_snapshot", "step_refused_input_unsupported", reason)
            stamped = self._stamp_trust(ctx, stage, spec_stage, attempt)
            if stamped is not None:
                return stamped
        if self._deadline_too_short(ctx, stage, spec_stage, attempt):
            return True
        if stage["input_snapshot_id"] is None and attempt["release_id"] is None:
            # No custody input: the execution grant needs a snapshot to bind (execution plane),
            # on every provider. A stage whose only inputs are public_artifact therefore fails
            # closed here until the grant path can bind no snapshot; give it a snapshot input.
            raise StepFailed(
                "issue_grant",
                "step_refused_input_unsupported",
                "public_only_stage_needs_a_snapshot_input: an execution grant binds a "
                "snapshot, so a stage whose only inputs are public_artifact cannot run yet; "
                "add a snapshot input (the public files are still fetched on the provider)",
            )
        if attempt["release_id"] is None:
            if self._sealed_input_refused(ctx, spec_stage, attempt):
                return True
            if spec_stage.holdout is not None and not self._open_holdout(ctx, spec_stage, attempt):
                return True
            return self._ensure_release(ctx, stage, spec_stage, attempt)
        return self._issue_grant(ctx, stage, spec_stage, attempt)

    def _sealed_input_refused(
        self, ctx: _Ctx, spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        """ADR 0068: re-check sealed partitions when the release is about to be created.

        A campaign approved before another campaign opened its claim (or before a holdout
        stage's outputs existed) is refused here, before anything is released. Unreadable plan
        seals fail the attempt too: nothing is released on a guess. So does a
        holdout stage on a plan-sealed snapshot that is not (or no longer) the plan's claim."""
        with self.store.runner_connection() as connection:
            try:
                reason = holdout.sealed_input_refusal(
                    connection, ctx.campaign["project_id"], spec_stage
                )
                # The plan check runs only when no input is refused, so an input refusal is
                # reported even if the plan check would raise (rule 5's order).
                if reason is None:
                    planned = holdout.plan_holdout_refusal(
                        connection,
                        ctx.spec,
                        spec_stage,
                        ctx.campaign["id"],
                        project_id=ctx.campaign["project_id"],
                    )
                    if planned is not None:
                        reason = f"{planned[0]}: {planned[1]}"
            except PlanSealRefused as error:
                reason = str(error)
        if reason is None:
            return False
        self._attempt_failed(ctx, spec_stage.key, attempt, holdout.SEALED_PARTITION, reason)
        return True

    def _holdout_opened(self, ctx: _Ctx, key: str) -> bool:
        return (
            self._one(
                "SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], key),
            )
            is not None
        )

    def _holdout_no_retry(
        self, ctx: _Ctx, spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        """Whether the stage's sealed holdout was released: it is never retried in place."""
        key = spec_stage.key
        return (
            spec_stage.holdout is not None
            and self._holdout_opened(ctx, key)
            and (self._holdout_stamped(ctx, key) or self._holdout_released(ctx, key, attempt))
        )

    def _holdout_stamped(self, ctx: _Ctx, key: str) -> bool:
        """Whether the stage's claim records a release, by any attempt (``_bind_release``)."""
        return (
            self._one(
                """SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?
                AND released_at IS NOT NULL""",
                (ctx.campaign["id"], key),
            )
            is not None
        )

    def _holdout_released(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """Whether this attempt's input release (or a grant on it) ever existed. It covers what
        the claim's stamp cannot: a crash between the release and the stamp, and a claim opened
        before the stamp existed.

        ``release_id`` alone is not enough: it is recorded after the release commits, and
        cleared when a release is renewed. The ``release_snapshot`` intent completes in the
        release's own transaction, so a completed one proves a release the row does not show."""
        if attempt["release_id"] is not None or attempt["grant_id"] is not None:
            return True
        return (
            self._one(
                """SELECT 1 FROM campaign_step_intents WHERE campaign_id=? AND stage_key=?
                AND attempt=? AND step='release_snapshot' AND status='done' LIMIT 1""",
                (ctx.campaign["id"], key, attempt["attempt"]),
            )
            is not None
        )

    def _bind_release(self, ctx: _Ctx, attempt: dict[str, Any], release_id: str) -> None:
        """Record the attempt's input release and, for a holdout stage, stamp its open claim as
        released, in one transaction. The release itself has already committed, so the stamp
        follows it; ``_holdout_released`` covers a crash in between."""
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                release_id=release_id,
            )
            claim = holdout.stamp_release(
                connection,
                ctx.campaign["id"],
                attempt["stage_key"],
                attempt["attempt"],
                _iso(self.now()),
            )
            if claim is not None:
                self.store.record_runner_event(
                    connection,
                    ctx.campaign,
                    "campaign.holdout_released",
                    {
                        "stage_key": claim["stage_key"],
                        "claim_id": claim["claim_id"],
                        "attempt": attempt["attempt"],
                        "release_id": release_id,
                    },
                )

    def _holdout_event(
        self,
        connection: sqlite3.Connection,
        campaign: Mapping[str, Any],
        claim: dict[str, Any],
        **extra: Any,
    ) -> None:
        """``campaign.holdout_scored``, ``_spent`` or ``_voided``, as the claim just closed."""
        if claim.get("verdict") is not None:
            extra["verdict"] = claim["verdict"]
        self.store.record_runner_event(
            connection,
            campaign,
            f"campaign.holdout_{claim['status']}",
            {
                "stage_key": claim["stage_key"],
                "claim_id": claim["claim_id"],
                "close_reason": claim["close_reason"],
                **extra,
            },
        )

    def _open_holdout(self, ctx: _Ctx, spec_stage: NormalStage, attempt: dict[str, Any]) -> bool:
        """ADR 0068: open the stage's one-time holdout claim before any input is released.

        The claim and its event commit together. When another campaign or stage already holds
        the (partition, scope) claim the attempt fails permanently and nothing is released."""
        assert ctx.approval is not None
        stamp = _iso(self.now())
        refused: str | None = None
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            existed = connection.execute(
                "SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?",
                (ctx.campaign["id"], spec_stage.key),
            ).fetchone()
            reused = (
                existed is not None
                and connection.execute(
                    """SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?
                AND attempt<>? AND release_id IS NOT NULL
                UNION ALL SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=?
                AND stage_key=? AND released_attempt<>? LIMIT 1""",
                    (ctx.campaign["id"], spec_stage.key, attempt["attempt"]) * 2,
                ).fetchone()
            )
            if reused:
                # Defense in depth: an earlier attempt already released the partition.
                held = False
                claim = {
                    **next(
                        c
                        for c in holdout.campaign_claims(connection, ctx.campaign["id"])
                        if c["stage_key"] == spec_stage.key
                    ),
                    "project_id": ctx.campaign["project_id"],  # its own claim, for the reason
                }
            else:
                try:
                    held, claim = holdout.open_claim(
                        connection, ctx.campaign, ctx.approval, spec_stage, stamp, spec=ctx.spec
                    )
                except PlanSealRefused as error:
                    refused = str(error)
                    held = False
            if held and existed is None:
                self.store.record_runner_event(
                    connection,
                    ctx.campaign,
                    "campaign.holdout_claimed",
                    {
                        "stage_key": spec_stage.key,
                        "claim_id": claim["claim_id"],
                        "partition_digest": claim["partition_digest"],
                        "claim_scope": claim["claim_scope"],
                        "attempt": attempt["attempt"],
                    },
                )
        if held:
            return True
        if refused is not None:
            self._attempt_failed(ctx, spec_stage.key, attempt, holdout.SEALED_PARTITION, refused)
            return False
        self._attempt_failed(
            ctx,
            spec_stage.key,
            attempt,
            holdout.HOLDOUT_ALREADY_CLAIMED,
            holdout.claim_holder_reason(claim, ctx.campaign["project_id"]),
        )
        return False

    def _queue_wait_holding(self, ctx: _Ctx, key: str, latest: dict[str, Any]) -> bool:
        """True while the latest attempt was released before its route only because the
        executor's queue was full and the executor still reports itself full (ADR 0241
        addendum): the next attempt number is spent when it can be admitted, not on another
        wait. Bounded by ``QUEUE_WAIT_HOLD_MAX_SECONDS``; one event per wait."""
        from . import campaign_salad_lease_lapse as lease_lapse

        record = lease_lapse.queue_wait_hold(self, ctx, latest, datetime.now(UTC))
        if record is None:
            return False
        self.emit_once(
            ctx,
            lease_lapse.QUEUE_WAIT_HOLD_EVENT,
            {"stage_key": key, "attempt": latest["attempt"]},
            {"attempt_id": latest["id"], **record},
        )
        self._actions.append(f"waiting:{key}:queue_wait")
        return True

    def _provider_wait_holding(self, ctx: _Ctx, key: str) -> bool:
        """ADR 0298: True while the latest attempt was released because Salad's reads failed
        before its create and its 1/3/10-minute backoff has not passed."""
        from . import campaign_salad_provider_wait as provider_wait

        until = provider_wait.hold_until(self._attempts(ctx, key))
        if until is None or self.now() >= until:
            return False
        self._actions.append(f"waiting:{key}:provider_unreadable")
        return True

    def _lease_cap_waiting(
        self, ctx: _Ctx, key: str, spec_stage: NormalStage, latest: dict[str, Any]
    ) -> bool:
        """True while the stage's latest attempt closed ``lease_capped_by_expiry`` and no fresh
        lease could cover its run yet: no new attempt is placed (that would only loop) until an
        operator renews the expiring bound or the campaign is re-approved. One event per wait."""
        if latest["failure_class"] != lease_cap.LEASE_CAPPED_BY_EXPIRY:
            return False
        from .campaign_salad import salad_config

        try:
            ttl = salad_config(spec_stage).grant_ttl_seconds
        except StepFailed:
            ttl = None  # the decision's own reads still bound the wait
        # Control's wall clock, as the expiry bounds and the decision that closed the attempt.
        record = lease_cap.still_capped(self, ctx, latest, ttl, datetime.now(UTC))
        if record is None:
            return False
        self.emit_once(
            ctx,
            lease_cap.WAITING_EVENT,
            {"stage_key": key, "attempt": latest["attempt"]},
            {"attempt_id": latest["id"], **record},
        )
        self._actions.append(f"waiting:{key}:{lease_cap.LEASE_CAPPED_BY_EXPIRY}")
        return True

    def _deadline_too_short(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        """Refuse, before any release or grant, a window that cannot hold the stage.

        True once the attempt and stage are failed closed with ``deadline_too_short``."""
        assert ctx.approval is not None
        key = stage["stage_key"]
        with self.store.runner_connection() as connection:
            if self.steps.completed(
                connection, ctx.campaign["id"], key, attempt["attempt"], "issue_grant", 0
            ):
                return False
        worker = self._provider(spec_stage).grant_request(self, ctx, spec_stage).worker_principal_id
        limits = [_parse_utc(ctx.approval["expires_at"])]
        limits += [
            _parse_utc(row["expires_at"])
            for row in self._rows(
                """SELECT expires_at FROM credentials WHERE revoked_at IS NULL
                AND expires_at IS NOT NULL AND principal_id IN (?, ?)""",
                (ctx.approval["approving_principal_id"], worker),
            )
        ]
        remaining = int((min(limits) - self.now()).total_seconds())
        required = int(spec_stage.max_duration_seconds) + SETTLE_MARGIN_SECONDS
        if remaining >= required:
            return False
        detail = (
            f"remaining window {remaining}s is shorter than the required {required}s "
            f"(max_duration {int(spec_stage.max_duration_seconds)}s + settle margin "
            f"{SETTLE_MARGIN_SECONDS}s); a re-approval is needed"
        )
        self._attempt_failed(ctx, key, attempt, "deadline_too_short", detail)
        self.emit_once(
            ctx,
            "campaign.stage_deadline_too_short",
            {"stage_key": key},
            {"remaining_seconds": remaining, "required_seconds": required, "reason": detail},
        )
        return self._stage_failed(ctx, key, "deadline_too_short")

    def _stamp_trust(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool | None:
        """Admit the input again for a retry attempt and record the trust evidence on it.

        Returns None once stamped; True when the input is no longer admitted (refused)."""
        key = stage["stage_key"]
        snapshot_id = stage["input_snapshot_id"]
        worker = self._provider(spec_stage).grant_request(self, ctx, spec_stage).worker_principal_id
        narrowed = frozenset(spec_stage.send_classes) if spec_stage.send_classes else None
        if snapshot_id is None:
            return self._stamp_public(ctx, key, spec_stage, attempt)
        try:
            with self.store.runner_connection() as connection:
                admitted = provider_trust.provider_admits(
                    connection,
                    spec_stage.provider,
                    worker,
                    snapshot_id,
                    narrowed,
                    (ctx.approval or {}).get("trust_policy_digest"),
                )
        except DataClassRefused as error:
            return self._input_refused(
                ctx,
                key,
                spec_stage,
                snapshot_id,
                stage["input_snapshot_digest"],
                stage["input_data_class"] or stage_input_class(ctx.spec, key),
                str(error),
                worker,
            )
        entries = self._input_entries(ctx, spec_stage, snapshot_id)
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                provider_id=spec_stage.provider,
                trust_policy_digest=admitted.policy_digest,
                admission_basis=admitted.basis,
            )
            write_io(
                connection, ctx.campaign, key, attempt["id"], "input", entries, _iso(self.now())
            )
        return None

    def _release_must_wait(
        self,
        ctx: _Ctx,
        stage: dict[str, Any],
        attempt: dict[str, Any],
        active: dict[str, Any] | None,
    ) -> bool:
        """ADR 0167: a campaign that gave its release back on pause waits for the snapshot
        (first come, first served) instead of failing the stage when another campaign holds it,
        and nobody takes a free snapshot ahead of an earlier waiter. A campaign that never
        gave a release back keeps the original refusal."""
        snapshot_id = stage["input_snapshot_id"]
        with self.store.runner_connection() as connection:
            ahead = release_waiters_ahead(
                connection, ctx.campaign["project_id"], snapshot_id, attempt
            )
            returning = freed_by_pause(connection, ctx.campaign, snapshot_id)
            held_by_other = False
            if active is not None and _parse_utc(active["expires_at"]) > self.now():
                held_by_other = (
                    connection.execute(
                        "SELECT 1 FROM campaign_stage_attempts "
                        "WHERE campaign_id=? AND release_id=?",
                        (ctx.campaign["id"], active["id"]),
                    ).fetchone()
                    is None
                )
            if not ahead and not (held_by_other and returning):
                return False  # free, or the original refusal for a first-time request
            self._emit_once_in(
                connection,
                ctx,
                RELEASE_WAITING_EVENT,
                {"stage_key": stage["stage_key"], "attempt_id": attempt["id"]},
                {
                    "attempt": attempt["attempt"],
                    "snapshot_id": snapshot_id,
                    "reason": "held_by_campaign" if held_by_other else "earlier_waiter",
                    "returning_from_pause": returning,
                },
            )
        return True

    def _ensure_release(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        assert ctx.approval is not None
        request = self._provider(spec_stage).grant_request(self, ctx, spec_stage)
        worker = request.worker_principal_id
        classification = stage["input_data_class"] or stage_input_class(ctx.spec, key)
        need_until = self.now() + timedelta(seconds=request.ttl_seconds + RELEASE_SLACK_SECONDS)
        active = self._one(
            """SELECT * FROM snapshot_releases WHERE snapshot_id=? AND worker_principal_id=?
            AND status='active'""",
            (stage["input_snapshot_id"], worker),
        )
        if self._release_must_wait(ctx, stage, attempt, active):
            raise _Waiting
        owned = None
        if active is not None:
            owned = self._one(
                "SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND release_id=?",
                (ctx.campaign["id"], active["id"]),
            )
        if active is not None and owned is None:
            # A release_snapshot that committed before the attempt row recorded it is ours.
            # Read outside the transaction below: it opens its own.
            slot = self._release_ordinal(ctx, key, attempt)
            with self.store.runner_connection() as connection:
                done = self.steps.completed(
                    connection,
                    ctx.campaign["id"],
                    key,
                    attempt["attempt"],
                    "release_snapshot",
                    slot,
                )
            if done is not None and done.response.get("id") == active["id"]:
                self._bind_release(ctx, attempt, active["id"])
                return True
            # An expired release is never active, whoever held it: it does not refuse this
            # campaign, and release_snapshot lapses it in the new release's transaction.
            if _parse_utc(active["expires_at"]) > self.now():
                with self.store.runner_connection() as connection:
                    detail = holder_refusal(connection, active, ctx.campaign["org_id"])
                raise StepFailed("release_snapshot", "step_refused_release_unavailable", detail)
        elif active is not None:
            # A release that already reaches as far as a new one could (the approval or a
            # credential caps both) is reused: revoking it would buy no time and would pull it
            # from under a parallel sibling stage that shares the snapshot and worker.
            reach = self._release_reach(ctx, worker, _parse_utc(attempt["updated_at"]))
            if (
                _parse_utc(active["expires_at"]) >= min(need_until, reach)
                and active["classification"] == classification
                and active["digest"] == stage["input_snapshot_digest"]
            ):
                self._bind_release(ctx, attempt, active["id"])
                return True
            if self._release_held_elsewhere(ctx, active["id"], attempt):
                # Never revoke a release a sibling's unfinished attempt or a live grant holds:
                # wait for it to be given back, then replace it on a later pass.
                self.emit_once(
                    ctx,
                    "campaign.stage_waiting_release",
                    {"stage_key": key},
                    {"attempt": attempt["attempt"], "release_id": active["id"]},
                )
                raise _Waiting
            self._step(
                ctx,
                key,
                attempt["attempt"],
                "revoke_release",
                0,
                lambda: ({"release_id": active["id"]}, {"expected_revision": active["revision"]}),
            )
            return True
        expiry = self._release_reach(ctx, worker, _parse_utc(attempt["updated_at"]))
        result = self._step(
            ctx,
            key,
            attempt["attempt"],
            "release_snapshot",
            self._release_ordinal(ctx, key, attempt),
            lambda: (
                {"snapshot_id": stage["input_snapshot_id"]},
                {
                    "expected_digest": stage["input_snapshot_digest"],
                    "worker_principal_id": worker,
                    "classification": classification,
                    "permits_worker_transfer": True,
                    "rationale": (
                        f"Pre-approved by campaign {ctx.campaign['id']} spec "
                        f"{ctx.campaign['spec_digest']} for stage {key}"
                    ),
                    "expires_at": _iso(expiry),
                },
            ),
        )
        self._bind_release(ctx, attempt, result.response["id"])
        return True

    def _limits_allow(
        self, project_id: str, hold: int, attempt: dict[str, Any] | None = None
    ) -> bool:
        """The project limits admit one more grant, behind every attempt queued earlier
        (fair FIFO: a freed slot goes to the longest waiter, never to a newcomer)."""
        with self.store.runner_connection() as connection:
            ahead = 0 if attempt is None else waiters_ahead(connection, project_id, attempt)
            return placement.project_limits_allow(connection, project_id, hold, ahead)

    def _note_waiting_limits(self, ctx: _Ctx, key: str, hold: int, attempt: dict[str, Any]) -> None:
        """One event per attempt when project limits keep it from getting a grant; it also
        puts the attempt in the FIFO line (``waiters_ahead``)."""
        with self.store.runner_connection() as connection:
            seen = connection.execute(
                """SELECT 1 FROM events WHERE project_id=? AND event_type=?
                AND json_extract(payload_json, '$.campaign_id')=?
                AND json_extract(payload_json, '$.stage_key')=?
                AND json_extract(payload_json, '$.attempt_id')=? LIMIT 1""",
                (
                    ctx.campaign["project_id"],
                    "campaign.stage_waiting_limits",
                    ctx.campaign["id"],
                    key,
                    attempt["id"],
                ),
            ).fetchone()
            if seen is None:
                self.store.record_runner_event(
                    connection,
                    ctx.campaign,
                    "campaign.stage_waiting_limits",
                    {
                        "stage_key": key,
                        "hold_cents": hold,
                        "attempt": attempt["attempt"],
                        "attempt_id": attempt["id"],
                    },
                )

    def _issue_grant(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        with self.store.runner_connection() as connection:
            existing = self.steps.completed(
                connection, ctx.campaign["id"], key, attempt["attempt"], "issue_grant", 0
            )
        # A replay after a crash finds the intent already written (and maybe the grant
        # already created): it neither re-checks limits nor waits for a slot its own grant
        # holds, and its anchor stays fixed so the request rebuilds identically.
        fresh = existing is None and self._no_issue_intent(ctx, key, attempt)
        if fresh and not self._limits_allow(
            ctx.campaign["project_id"], spec_stage.max_exposure_cents, attempt
        ):
            self._note_waiting_limits(ctx, key, spec_stage.max_exposure_cents, attempt)
            raise _Waiting
        provider = self._provider(spec_stage)
        slot_free = getattr(provider, "slot_free", None)
        if fresh and slot_free is not None and not slot_free(self, ctx, spec_stage):
            # ADR 0048: the lifetime clock starts when a slot is free, not before.
            # ADR 0241: the wait names the limit that binds and carries the time it began
            # (``since``), so a stuck wait has a clock and a named exit.
            from .campaign_salad_slots import held_summary

            ledger_of = getattr(provider, "slot_ledger", None)
            entry = ledger_of(self, ctx, spec_stage) if ledger_of is not None else None
            if entry is not None and entry["defer_reason"] is not None:
                limit = entry["defer_reason"]
            elif entry is not None and entry["binding_limit"] is not None:
                limit = entry["binding_limit"]
            else:
                limit = "control_width"
            self.emit_once(
                ctx,
                "campaign.stage_waiting_slot",
                {"stage_key": key, "limit": limit},
                {
                    "attempt": attempt["attempt"],
                    "since": self.stamp(),
                    "held_summary": held_summary(entry) if entry is not None else "none",
                    "exit": "a held slot frees, or the executor reports fresh capacity",
                },
            )
            raise _Waiting
        if fresh:
            # The grant's lifetime is anchored on the attempt's last update. Restart it now
            # that a slot is free so time spent waiting for one never eats the lifetime.
            self._set_attempt(attempt["id"])
            attempt = self._attempt(attempt["id"])
            if self._release_too_short(ctx, key, spec_stage, attempt):
                return True
        release = self._one(
            "SELECT expires_at FROM snapshot_releases WHERE id=?", (attempt["release_id"],)
        )
        assert release is not None
        request = self._provider(spec_stage).grant_request(self, ctx, spec_stage)
        anchor = _parse_utc(attempt["updated_at"])
        expiry = min(
            anchor + timedelta(seconds=request.ttl_seconds),
            _parse_utc(release["expires_at"]),
        )
        if request.expires_not_after is not None:
            expiry = min(expiry, _parse_utc(request.expires_not_after))
        result = self._step(
            ctx,
            key,
            attempt["attempt"],
            "issue_grant",
            0,
            lambda: (
                {"project_id": ctx.campaign["project_id"]},
                {
                    "task_id": stage["task_id"],
                    "expected_task_revision": stage["task_revision"],
                    "expected_plan_digest": stage["plan_digest"],
                    "worker_principal_id": request.worker_principal_id,
                    "snapshot_id": stage["input_snapshot_id"],
                    "pinned_image": spec_stage.image,
                    "expires_at": _iso(expiry),
                    "max_exposure_cents": spec_stage.max_exposure_cents,
                    "currency": "USD",
                    "acknowledges_unmeasured_infrastructure": True,
                },
            ),
        )
        # Read before the transaction: an adapter's manifest read may be slow and is never
        # allowed to hold the database.
        provenance = image_provenance(spec_stage, self._provider(spec_stage))
        with self.store.runner_connection() as connection:
            # The grant and its code record are one write (AGENTS.md): a crash leaves both or
            # neither, so a receipt never shows a grant whose code record is missing.
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                grant_id=result.response["id"],
                status="granted",
            )
            self._record_code_grant_in(
                connection, ctx, stage, spec_stage, attempt, request.worker_principal_id
            )
            self._emit_once_in(
                connection,
                ctx,
                IMAGE_PROVENANCE_EVENT,
                {"stage_key": stage["stage_key"], "attempt": attempt["attempt"]},
                provenance,
            )
            self._record_slot_reacquired(connection, ctx, key, attempt, result.response["id"])
        return True

    def _record_slot_reacquired(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        key: str,
        attempt: dict[str, Any],
        grant_id: str,
    ) -> None:
        """A grant issued after a paused-campaign release (ADR 0167) is the slot re-acquired:
        one event on the receipt, in the grant's own transaction."""
        previous = connection.execute(
            """SELECT id, attempt FROM campaign_stage_attempts WHERE campaign_id=?
            AND stage_key=? AND attempt<? AND failure_class=? AND failure_detail IN (?,?)
            ORDER BY attempt DESC LIMIT 1""",
            (ctx.campaign["id"], key, attempt["attempt"], NOT_STARTED, *UNLEASED_RELEASE_DETAILS),
        ).fetchone()
        if previous is None or previous["attempt"] != attempt["attempt"] - 1:
            return
        self.store.record_runner_event(
            connection,
            ctx.campaign,
            SLOT_REACQUIRED_EVENT,
            {
                "stage_key": key,
                "attempt": attempt["attempt"],
                "attempt_id": attempt["id"],
                "previous_attempt_id": previous["id"],
                "grant_id": grant_id,
                "released_by": "system",
                "automatic": True,
            },
        )

    def _record_code_grant_in(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        stage: dict[str, Any],
        spec_stage: NormalStage,
        attempt: dict[str, Any],
        worker_principal_id: str,
    ) -> None:
        """Record, in the caller's grant transaction, that the platform granted the attempt's
        worker access to the stage's pinned code input (ADR 0095): the digests, the provider,
        the trust basis and the code approval as it stood at grant time. Ids and digests only,
        never the files, argv or any bytes. It records the grant, not that the worker fetched
        the input."""
        summary = code_summary(connection, spec_stage)
        if summary is None:
            return
        row = connection.execute(
            """SELECT provider_id, trust_policy_digest, admission_basis
            FROM campaign_stage_attempts WHERE id=?""",
            (attempt["id"],),
        ).fetchone()
        delivery = code_delivery(
            summary,
            provider_id=row["provider_id"] or spec_stage.provider,
            worker_principal_id=worker_principal_id,
            trust_policy_digest=row["trust_policy_digest"],
            admission_basis=row["admission_basis"],
        )
        approval = snapshot_code_approval(connection, summary["snapshot_id"])
        self._emit_once_in(
            connection,
            ctx,
            CODE_GRANTED_EVENT,
            {"stage_key": stage["stage_key"], "attempt": attempt["attempt"]},
            {
                "attempt_id": attempt["id"],
                "input": summary["input"],
                "snapshot_id": summary["snapshot_id"],
                **delivery,
                "approved": approval is not None and approval.get("valid") is True,
                "approval_digest": _approval_digest(approval),
            },
        )

    def _release_too_short(
        self, ctx: _Ctx, key: str, spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        """Renew a snapshot release that would cut the grant short; True while doing so.

        The grant never outlives its release, and the release was made before the wait for a
        slot, so a long wait could leave it expiring inside the grant's lifetime. It is then
        revoked and the attempt's release cleared so the next pass makes a fresh one. A
        release another live grant still uses is left alone and the issue waits."""
        release = self._one("SELECT * FROM snapshot_releases WHERE id=?", (attempt["release_id"],))
        ttl = self._provider(spec_stage).grant_request(self, ctx, spec_stage).ttl_seconds
        wanted = _parse_utc(attempt["updated_at"]) + timedelta(seconds=ttl)
        if release is None or _parse_utc(release["expires_at"]) >= wanted:
            return False
        if self._release_ordinal(ctx, key, attempt):
            return False  # already renewed once for this attempt; never loop
        request = self._provider(spec_stage).grant_request(self, ctx, spec_stage)
        reachable = self._release_reach(
            ctx, request.worker_principal_id, _parse_utc(attempt["updated_at"])
        )
        if reachable <= _parse_utc(release["expires_at"]):
            return False  # a new release would end no later: the approval window is the cap
        if release["status"] != "active":
            # A release someone else revoked cannot be renewed through this attempt's steps
            # (its release step is already done), so the stage is refused, never retried.
            raise StepFailed(
                "release_snapshot",
                "step_refused_release_unavailable",
                "the snapshot release is no longer active and would end before the grant",
            )
        if self._one(
            """SELECT 1 FROM execution_grants WHERE snapshot_release_id=?
            AND status IN ('active','cancel_requested')""",
            (release["id"],),
        ):
            self.emit_once(
                ctx,
                "campaign.stage_waiting_release",
                {"stage_key": key},
                {"attempt": attempt["attempt"], "release_id": release["id"]},
            )
            raise _Waiting
        if self._release_held_elsewhere(ctx, release["id"], attempt, grants=False):
            # A parallel sibling stage that has not been granted yet shares this release.
            # Renewing it would revoke it under the sibling, and two such siblings waiting on
            # each other would never move: the grant is issued within the release when the
            # stage still fits, else the attempt fails closed before any grant (never a grant
            # cut short).
            return self._shared_release_too_short(ctx, key, spec_stage, attempt, release)
        self._step(
            ctx,
            key,
            attempt["attempt"],
            "revoke_release",
            RELEASE_RENEWAL_ORDINAL,
            lambda: ({"release_id": release["id"]}, {"expected_revision": release["revision"]}),
        )
        self._set_attempt(attempt["id"], release_id=None)
        return True

    def _release_reach(self, ctx: _Ctx, worker: str, anchor: datetime) -> datetime:
        """The latest a new release for ``worker`` could end: ``RELEASE_MAX_SECONDS`` after
        ``anchor``, capped by the approval and the approver's and worker's credentials.

        Whole seconds, as a release's ``expires_at`` is recorded, so a release made under the
        same caps compares equal (never a sub-second "later" that would renew it for nothing)."""
        assert ctx.approval is not None
        caps = [
            _parse_utc(row["expires_at"])
            for row in self._rows(
                """SELECT expires_at FROM credentials WHERE revoked_at IS NULL
                AND expires_at IS NOT NULL AND principal_id IN (?, ?)""",
                (ctx.approval["approving_principal_id"], worker),
            )
        ]
        reach = min(
            anchor + timedelta(seconds=RELEASE_MAX_SECONDS),
            _parse_utc(ctx.approval["expires_at"]),
            *caps,
        )
        return reach.replace(microsecond=0)

    def _shared_release_too_short(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        attempt: dict[str, Any],
        release: dict[str, Any],
    ) -> bool:
        """A release a sibling holds cannot be renewed: False when the grant capped at it still
        holds the stage, else the attempt and stage fail closed with ``deadline_too_short``
        (True), before any grant, hold of the provider or spend."""
        remaining = int((_parse_utc(release["expires_at"]) - self.now()).total_seconds())
        required = int(spec_stage.max_duration_seconds) + SETTLE_MARGIN_SECONDS
        if remaining >= required:
            return False
        detail = (
            f"the input release shared with a parallel stage ends in {remaining}s, shorter than "
            f"the required {required}s (max_duration {int(spec_stage.max_duration_seconds)}s + "
            f"settle margin {SETTLE_MARGIN_SECONDS}s), and it cannot be renewed while the "
            "other stage holds it"
        )
        self._attempt_failed(ctx, key, attempt, "deadline_too_short", detail)
        self.emit_once(
            ctx,
            "campaign.stage_deadline_too_short",
            {"stage_key": key},
            {"remaining_seconds": remaining, "required_seconds": required, "reason": detail},
        )
        return self._stage_failed(ctx, key, "deadline_too_short")

    def _release_held_elsewhere(
        self, ctx: _Ctx, release_id: str, attempt: dict[str, Any], *, grants: bool = True
    ) -> bool:
        """True while another unfinished attempt of this campaign that still needs the release
        for its grant (a parallel sibling stage past ``release_snapshot`` with no grant yet) or,
        unless ``grants`` is False, an active / cancel_requested grant uses the release.

        A sibling whose grant has ended no longer needs it, as before parallel stages."""
        marks = ",".join("?" for _ in TERMINAL_ATTEMPT)
        sibling = self._one(
            f"""SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND release_id=?
            AND id<>? AND grant_id IS NULL AND status NOT IN ({marks}) LIMIT 1""",
            (ctx.campaign["id"], release_id, attempt["id"], *sorted(TERMINAL_ATTEMPT)),
        )
        if sibling is not None:
            return True
        return grants and (
            self._one(
                """SELECT 1 FROM execution_grants WHERE snapshot_release_id=?
                AND status IN ('active','cancel_requested') LIMIT 1""",
                (release_id,),
            )
            is not None
        )

    def _release_ordinal(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> int:
        """The step slot for this attempt's release: fresh once it was renewed.

        Slot 1 of ``revoke_release`` belongs to the campaign's final release cleanup, so the
        renewal uses its own slot."""
        with self.store.runner_connection() as connection:
            renewed = self.steps.completed(
                connection,
                ctx.campaign["id"],
                key,
                attempt["attempt"],
                "revoke_release",
                RELEASE_RENEWAL_ORDINAL,
            )
        return RELEASE_RENEWAL_ORDINAL if renewed is not None else 0

    def _no_issue_intent(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """True while no ``issue_grant`` intent exists for the attempt (pending or done)."""
        return (
            self._one(
                """SELECT 1 FROM campaign_step_intents WHERE campaign_id=? AND stage_key=?
                AND attempt=? AND step='issue_grant' LIMIT 1""",
                (ctx.campaign["id"], key, attempt["attempt"]),
            )
            is None
        )

    def _do_admit(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]

        def build() -> tuple[dict[str, str], dict[str, Any]]:
            variant = self._one(
                "SELECT revision, design_revision FROM research_experiment_variants WHERE id=?",
                (stage["variant_id"],),
            )
            experiment = self._one(
                "SELECT current_design_revision FROM research_experiments WHERE id=?",
                (stage["experiment_id"],),
            )
            assert variant is not None and experiment is not None
            return {"variant_id": stage["variant_id"]}, {
                "expected_variant_revision": variant["revision"],
                "expected_design_revision": experiment["current_design_revision"],
                "grant_id": attempt["grant_id"],
            }

        result = self._step(ctx, key, attempt["attempt"], "admit_attempt", 0, build)
        admitted = result.response["id"]
        gate = spec_stage.gate_evidence
        if gate is not None:
            # Record the admitted id first so a refused binding unwinds the real attempt. The
            # split, seed and metrics come only from the approved spec, before dispatch.
            self._set_attempt(attempt["id"], admitted_attempt_id=admitted)
            self._step(
                ctx,
                key,
                attempt["attempt"],
                "bind_split",
                0,
                lambda: (
                    {"attempt_id": admitted, "split_lock_id": gate.anchor_lock_id},
                    self._bind_split_body(admitted, gate),
                ),
            )
        self._set_attempt(attempt["id"], admitted_attempt_id=admitted, status="admitted")
        self._provider(spec_stage).after_admit(self, ctx, self._attempt(attempt["id"]))
        self._set_stage(ctx, key, status="running")
        return True

    def _bind_split_body(self, admitted: str, gate: Any) -> dict[str, Any]:
        """The ``bind_split`` body: one lock keeps today's bytes; a lock set names every lock."""
        locks: dict[str, Any] = (
            {"split_lock_ids": list(gate.split_lock_ids)}
            if gate.split_lock_ids is not None
            else {"split_lock_id": gate.split_lock_id}
        )
        return {
            "expected_revision": self._admitted_revision(admitted),
            **locks,
            "seed": gate.seed,
            "metrics": [m.model_dump(mode="json") for m in gate.metrics],
        }

    # -- attempt lifecycle: observation ---------------------------------------------

    def _observe(self, attempt: dict[str, Any]) -> dict[str, Any]:
        with self.store.runner_connection() as connection:
            return self._observe_in(connection, attempt)

    @staticmethod
    def _observe_in(connection: sqlite3.Connection, attempt: Mapping[str, Any]) -> dict[str, Any]:
        """``_observe`` inside a transaction the caller already holds."""
        grant = connection.execute(
            "SELECT * FROM execution_grants WHERE id=?", (attempt["grant_id"],)
        ).fetchone()
        leases = connection.execute(
            "SELECT count(*) FROM execution_leases WHERE grant_id=?", (attempt["grant_id"],)
        ).fetchone()[0]
        operation = connection.execute(
            "SELECT operation_id FROM external_operations WHERE grant_id=?",
            (attempt["grant_id"],),
        ).fetchone()
        reconciliation = receipt = None
        if operation is not None:
            reconciliation = current_operation_reconciliation(connection, operation["operation_id"])
            receipt = connection.execute(
                "SELECT receipt_digest, exit_code FROM execution_run_receipts WHERE operation_id=?",
                (operation["operation_id"],),
            ).fetchone()
        manifest = connection.execute(
            "SELECT id, manifest_digest, artifacts_json FROM artifact_manifests WHERE grant_id=?",
            (attempt["grant_id"],),
        ).fetchone()
        return {
            "grant": dict(grant),
            "leases": leases,
            "operation_id": operation["operation_id"] if operation else None,
            "reconciliation": reconciliation,
            "receipt": dict(receipt) if receipt else None,
            "manifest": dict(manifest) if manifest else None,
            # A manifest that lists fewer files than the plan declares never stands for a
            # complete run (it is written only for an interrupted or retryable attempt).
            "manifest_partial": manifest is not None
            and grant_manifest_is_partial(connection, grant, manifest["artifacts_json"]),
        }

    def _outputs_arriving(self, ctx: _Ctx, attempt: dict[str, Any], seen: dict[str, Any]) -> bool:
        """Whether this exited attempt's outputs are still reaching control (ADR 0064)."""
        with self.store.runner_connection() as connection:
            recorded = exit_recorded_at(connection, seen["reconciliation"])
            deadline = hold_deadline(seen["grant"], recorded, _approval_expiry(ctx))
            return uploads_arriving(
                connection,
                attempt["grant_id"],
                self.now(),
                self.upload_progress,
                deadline,
                None if seen["manifest"] else recorded,
            )

    def _do_observe(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        seen = self._observe(attempt)
        grant = seen["grant"]
        expired = self.now() >= _parse_utc(grant["expires_at"])
        if grant["status"] == "reconciled":
            # Our own reconcile may have committed with the attempt update lost: finish it as T1.
            with self.store.runner_connection() as connection:
                ours = self.steps.completed(
                    connection,
                    ctx.campaign["id"],
                    key,
                    attempt["attempt"],
                    "reconcile_unattempted",
                    0,
                )
            if ours is not None and seen["operation_id"] is None:
                self._finish_attempt(
                    attempt, "failed_transient", "t1_grant_expired_unleased", ours.response
                )
                return True
            self._set_attempt(
                attempt["id"],
                status="unknown",
                failure_class="observed_unknown",
                failure_detail="grant was reconciled outside the campaign",
            )
            return True
        if seen["operation_id"] is None:
            if seen["leases"] == 0 and expired:
                result = self._step(
                    ctx,
                    key,
                    attempt["attempt"],
                    "reconcile_unattempted",
                    0,
                    lambda: ({"grant_id": grant["id"]}, {"expected_revision": grant["revision"]}),
                )
                self._finish_attempt(
                    attempt, "failed_transient", "t1_grant_expired_unleased", result.response
                )
                return True
            if seen["leases"] and expired:
                self._set_attempt(
                    attempt["id"],
                    status="unknown",
                    failure_class="observed_unknown",
                    failure_detail="leased grant expired without an operation",
                )
                return True
            raise _Waiting
        reconciliation = seen["reconciliation"]
        if reconciliation is None and not expired:
            # The operation is recorded at lease time; the worker's first observation
            # follows. No observation yet is not "unknown": wait until the grant expires.
            raise _Waiting
        state = reconciliation["observed_state"] if reconciliation else "unknown"
        confirmed = bool(reconciliation and reconciliation["termination_confirmed"])
        if state == "running":
            if attempt["status"] != "running":
                self._set_attempt(
                    attempt["id"], status="running", operation_id=seen["operation_id"]
                )
                return True
            raise _Waiting
        if state != "exited" or not confirmed:
            self._set_attempt(
                attempt["id"],
                status="unknown",
                failure_class="observed_unknown",
                operation_id=seen["operation_id"],
                failure_detail=f"observed {state}, termination confirmed={confirmed}",
            )
            return True
        receipt, manifest = seen["receipt"], seen["manifest"]
        if (receipt is None or (manifest is None and receipt["exit_code"] == 0)) and (
            self._outputs_arriving(ctx, attempt, seen)
        ):
            raise _Waiting  # outputs still uploading: do not mark it unknown (ADR 0064)
        if receipt is None:
            if expired:
                self._set_attempt(
                    attempt["id"],
                    status="unknown",
                    failure_class="missing_receipt",
                    operation_id=seen["operation_id"],
                    failure_detail="exited without a run receipt before grant expiry",
                )
                return True
            raise _Waiting
        if (manifest is None or seen["manifest_partial"]) and receipt["exit_code"] == 0:
            self._set_attempt(
                attempt["id"],
                status="unknown",
                failure_class="missing_manifest",
                operation_id=seen["operation_id"],
                failure_detail=(
                    "successful exit without a quarantined output manifest"
                    if manifest is None
                    else "successful exit with a partial output manifest"
                ),
            )
            return True
        self._set_attempt(
            attempt["id"],
            status="exited",
            operation_id=seen["operation_id"],
            run_receipt_digest=receipt["receipt_digest"],
            exit_code=receipt["exit_code"],
            manifest_id=manifest["id"] if manifest else None,
            manifest_digest=manifest["manifest_digest"] if manifest else None,
        )
        return True

    def _finish_attempt(
        self,
        attempt: dict[str, Any],
        status: str,
        failure_class: str | None,
        response: Mapping[str, Any],
    ) -> None:
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status=status,
                failure_class=failure_class,
            )
            self._settle(
                connection,
                attempt["id"],
                int(response.get("settlement_cents") or 0),
                "unclaimed_zero",
            )

    # -- attempt lifecycle: collection ----------------------------------------------

    def _do_collect(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        manifest_id = attempt["manifest_id"]
        if manifest_id is not None:
            self._release_manifest(
                ctx,
                key,
                attempt["attempt"],
                manifest_id,
                attempt["manifest_digest"],
                hold=self._verified_hold(ctx, key, spec_stage, attempt["attempt"]),
            )
        self._set_attempt(attempt["id"], status="collected")
        return True

    def _release_manifest(
        self,
        ctx: _Ctx,
        key: str,
        attempt_number: int,
        manifest_id: str,
        manifest_digest: str | None = None,
        hold: Callable[[], bool] | None = None,
    ) -> None:
        """Record the pre-approved ``retain_quarantined`` disposition and release the manifest's
        custody (the two steps that make its files composable as an input). ``hold``: a verified
        run's refusal is held (ADR 0237)."""
        if manifest_digest is None:
            manifest_digest = self._manifest_digest(manifest_id)
        rationale = (
            f"Pre-approved by campaign {ctx.campaign['id']} spec {ctx.campaign['spec_digest']}"
        )
        for step, table, extra in (
            ("record_disposition", "artifact_dispositions", {"disposition": "retain_quarantined"}),
            ("custody_release", "artifact_custody_releases", {"action": "release"}),
        ):
            self._step(
                ctx,
                key,
                attempt_number,
                step,
                0,
                lambda table=table, extra=extra: (
                    {"manifest_id": manifest_id},
                    {
                        "expected_manifest_digest": manifest_digest,
                        "expected_revision": self._latest_revision(table, manifest_id),
                        **extra,
                        "rationale": rationale,
                    },
                ),
                hold=hold,
            )

    def _latest_revision(self, table: str, manifest_id: str) -> int:
        row = self._one(
            f"SELECT max(revision) AS r FROM {table} WHERE manifest_id=?", (manifest_id,)
        )
        return int(row["r"] or 0) if row else 0

    def _admitted_revision(self, admitted_id: str) -> int:
        row = self._one(
            "SELECT revision FROM research_experiment_admitted_attempts WHERE id=?", (admitted_id,)
        )
        assert row is not None
        return int(row["revision"])

    def _observation(self, spec_stage: NormalStage, attempt: dict[str, Any]) -> Any:
        """The provider's report on a collected attempt (read-only)."""
        observed = self._provider(spec_stage).observe(self, dict(attempt))
        if observed.outcome != "succeeded":
            return observed
        # ADR 0134: a reported transfer outside the stage's egress allowlist is an invariant
        # breach whatever the provider's own verdict: the attempt fails and its outputs are not
        # a usable result. The violation stays on the receipt.
        with self.store.runner_connection() as connection:
            refused = transfer_violations(connection, attempt, spec_stage)
        if not refused:
            return observed
        hosts = ", ".join(sorted({str(item["host"]) for item in refused}))
        return dataclasses.replace(
            observed,
            outcome="failed_permanent",
            failure_class="egress_violation",
            detail=f"transfer outside the egress allowlist: {hosts}",
        )

    def _attempt_passed(self, spec_stage: NormalStage, attempt: dict[str, Any]) -> bool:
        return self._observation(spec_stage, attempt).outcome == "succeeded"

    def _failure_reason(self, spec_stage: NormalStage, attempt: dict[str, Any]) -> str:
        return self._observation(spec_stage, attempt).detail[:500]

    def _do_resolve(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        succeeded = self._attempt_passed(spec_stage, attempt)
        self._step(
            ctx,
            stage["stage_key"],
            attempt["attempt"],
            "resolve_attempt",
            0,
            lambda: (
                {"attempt_id": attempt["admitted_attempt_id"]},
                {
                    "expected_revision": self._admitted_revision(attempt["admitted_attempt_id"]),
                    "outcome": "succeeded" if succeeded else "failed",
                    "reason": None if succeeded else self._failure_reason(spec_stage, attempt),
                },
            ),
            hold=self._verified_hold(ctx, stage["stage_key"], spec_stage, attempt["attempt"]),
        )
        self._set_attempt(attempt["id"], status="resolved")
        return True

    def _do_evidence(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        if not self._attempt_passed(spec_stage, attempt):
            return self._do_reconcile(ctx, stage, spec_stage, attempt)
        key = stage["stage_key"]
        manifest = self._one(
            "SELECT artifacts_json FROM artifact_manifests WHERE id=?", (attempt["manifest_id"],)
        )
        artifacts = json.loads(manifest["artifacts_json"]) if manifest else []
        by_path = {item["relative_path"]: item["id"] for item in artifacts}
        admitted = attempt["admitted_attempt_id"]
        if artifacts:
            self._step(
                ctx,
                key,
                attempt["attempt"],
                "link_artifacts",
                0,
                lambda: (
                    {"attempt_id": admitted},
                    {
                        "expected_revision": self._admitted_revision(admitted),
                        "artifact_ids": sorted({item["id"] for item in artifacts}),
                    },
                ),
                hold=self._verified_hold(ctx, key, spec_stage, attempt["attempt"]),
            )
            self._record_provider_fetch(ctx, key, spec_stage, attempt, by_path)
        measurements: list[dict[str, Any]] = []
        for index, metric in enumerate(spec_stage.metrics):
            artifact_id = by_path.get(metric.path)
            entry: dict[str, Any] = {
                "name": metric.name,
                "artifact_id": artifact_id,
                "json_pointer": metric.json_pointer,
                "id": None,
                "value": None,
            }
            if artifact_id is not None:
                try:
                    result = self._step(
                        ctx,
                        key,
                        attempt["attempt"],
                        "derive_measurement",
                        index,
                        lambda aid=artifact_id, m=metric: (
                            {"attempt_id": admitted},
                            {
                                "expected_revision": self._admitted_revision(admitted),
                                "name": m.name,
                                "artifact_id": aid,
                                "json_pointer": m.json_pointer,
                            },
                        ),
                        hold=self._verified_hold(ctx, key, spec_stage, attempt["attempt"]),
                    )
                    entry["id"] = result.response["id"]
                    entry["value"] = result.response["value"]["number"]
                except StepHeld:
                    raise  # ADR 0253: retryable bookkeeping hold, never "not recorded"
                except StepFailed as error:
                    log.warning(
                        "derive_measurement failed: class=%s message=%s metric=%s",
                        error.error_class,
                        # ADR 0262: bounded and redacted; never SQL or a traceback.
                        held_reasons.redacted_message(error.detail or str(error)),
                        metric.name,
                    )
                    entry["value"] = None  # recorded as not_recorded, never inferred
                    entry["derive_error_class"] = error.error_class
                    # ADR 0259: why a replay could not change it (a late or ineligible
                    # output, a missing value), as a closed code; never the message itself.
                    code = bookkeeping.derive_refusal_code(error.detail)
                    if code is not None:
                        entry["derive_refusal"] = code
                gate_names = (
                    {m.name for m in spec_stage.gate_evidence.metrics}
                    if spec_stage.gate_evidence is not None
                    else set()
                )
                if entry["id"] is not None and metric.name in gate_names:
                    # ADR 0049: the measurement becomes a gate metric record under this
                    # campaign's approval. A refusal leaves no record, which blocks any
                    # unlock that needs it (fail closed); it is never retried as success.
                    try:
                        record = self._step(
                            ctx,
                            key,
                            attempt["attempt"],
                            "record_gate_metric",
                            index,
                            lambda mid=entry["id"]: (
                                {"attempt_id": admitted},
                                {"measurement_id": mid, "checkpoint_sha": None},
                            ),
                        )
                        entry["gate_metric_record_id"] = record.response["id"]
                    except StepFailed as error:
                        entry["gate_metric_record_id"] = None
                        entry["gate_metric_error"] = error.error_class
            measurements.append(entry)
        for index, output in enumerate(spec_stage.outputs):
            if output.evidence is None:
                continue
            # ADR 0052: the platform ingests the stage's typed evidence rows itself. A refusal
            # (a gap, an extra cell, a lock mismatch) ingests nothing and is recorded as a
            # not-recorded entry, so any unlock that needs the rows stays closed.
            artifact_id = by_path.get(output.path)
            entry = {
                "name": f"evidence_rows.{output.name}",
                "artifact_id": artifact_id,
                "json_pointer": "",
                "id": None,
                "value": None,
            }
            if artifact_id is not None:
                try:
                    result = self._step(
                        ctx,
                        key,
                        attempt["attempt"],
                        "ingest_evidence_rows",
                        index,
                        lambda aid=artifact_id, o=output: (
                            {"attempt_id": admitted},
                            {
                                "expected_revision": self._admitted_revision(admitted),
                                "output_name": o.name,
                                "artifact_id": aid,
                            },
                        ),
                    )
                    entry["value"] = result.response["rows"]
                    entry["artifact_sha256"] = result.response["artifact_sha256"]
                except StepFailed as error:
                    entry["error_class"] = error.error_class
            measurements.append(entry)
        self._set_attempt(
            attempt["id"], status="measured", measurements_json=json.dumps(measurements)
        )
        return True

    def _record_provider_fetch(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        attempt: dict[str, Any],
        by_path: dict[str, str],
    ) -> None:
        """ADR 0097: a provider-run stage with pinned public files has its fetch rows read by
        control from the retained output.json and checked against the frozen pins. Only for a
        provider that takes the step (a local worker reports its own); a refusal records
        nothing, so the receipt stays ``declared_only`` and the passed stage is unaffected."""
        if not any(getattr(s, "kind", None) == "public_artifact" for s in spec_stage.inputs):
            return
        artifact_id = by_path.get(PROVIDER_FETCH_OUTPUT)
        if artifact_id is None:
            return
        try:
            steps = self._provider(spec_stage).descriptor.delegable_steps
        except KeyError:
            return
        if "record_provider_fetch" not in steps:
            return
        admitted = attempt["admitted_attempt_id"]
        try:
            self._step(
                ctx,
                key,
                attempt["attempt"],
                "record_provider_fetch",
                0,
                lambda: (
                    {"attempt_id": admitted},
                    {
                        "expected_revision": self._admitted_revision(admitted),
                        "artifact_id": artifact_id,
                    },
                ),
            )
        except StepFailed:
            pass  # nothing recorded: the pins stay declared_only, never inferred

    def _do_reconcile(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        grant_id = attempt["grant_id"]
        settlement, basis = self._settlement_for(spec_stage, attempt)
        detail = str(attempt["failure_detail"] or "").removeprefix("salad:")
        if attempt["failure_class"] in GUARDIAN_CLOSED_NO_OUTPUT_CLASSES or detail.startswith(
            GUARDIAN_CLOSED_NO_OUTPUT_CLASSES
        ):
            # ADR 0212 (and its lost-route addendum): with no worker-confirmed exit, the
            # guardian's terminal close is the termination evidence; the Salad driver re-checks
            # it as it reconciles.
            closed = getattr(self._provider(spec_stage), "reconcile_closed_no_output", None)
            if closed is not None and closed(self, ctx, attempt, settlement, basis):
                return True

        def build() -> tuple[dict[str, str], dict[str, Any]]:
            grant = self._one("SELECT revision FROM execution_grants WHERE id=?", (grant_id,))
            assert grant is not None
            return {"grant_id": grant_id}, {
                "expected_revision": grant["revision"],
                "settlement_cents": settlement,
                "provider_terminated": True,
            }

        result = self._step(
            ctx,
            stage["stage_key"],
            attempt["attempt"],
            "reconcile_grant",
            0,
            build,
            hold=self._verified_hold(ctx, stage["stage_key"], spec_stage, attempt["attempt"]),
        )
        settled = int(result.response.get("settlement_cents") or 0)
        if settled != settlement:
            # A replayed step carries the amount it was first run with; if the settlement has
            # since changed (a human charge arrived) the basis would describe another amount.
            self.block_settlement_mismatch(attempt)
            return True
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="reconciled",
            )
            self._settle(connection, attempt["id"], settled, basis)
        return True

    def _do_conclude(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        observed = self._observation(spec_stage, attempt)
        if observed.outcome == "succeeded":
            stop = resource_limit_stop(
                spec_stage.retry.resource_limit_metrics, attempt["measurements_json"]
            )
            infra = (
                None
                if stop is None
                else self._infra_failure(
                    ctx,
                    stage["stage_key"],
                    spec_stage,
                    attempt,
                    attempt["exit_code"],
                    "succeeded",
                    "",
                    stop=stop,
                )
            )
            if infra is None:
                problems = metric_problems(spec_stage, attempt["measurements_json"])
                if problems:
                    # ADR 0239: a clean exit that did not produce what the spec declares is
                    # a stage failure, never infrastructure and never a success.
                    self._set_attempt(
                        attempt["id"],
                        status="failed_permanent",
                        failure_class=METRICS_INCOMPLETE,
                        failure_detail=metric_failure_detail(problems),
                    )
                    return True
                return self._lineage(ctx, stage, spec_stage, attempt)
            self._set_attempt(
                attempt["id"], status=infra[0], failure_class=infra[1], failure_detail=infra[2]
            )
            return True
        failure_class = (
            observed.failure_class
            if observed.failure_class in FAILURE_CLASSES
            else "observed_class_unrecognized"
        )
        status = {
            "failed_transient": "failed_transient",
            "failed_permanent": "failed_permanent",
        }.get(observed.outcome, "unknown")
        if status == "unknown":
            failure_class = "observed_unknown"
        detail = observed.detail[:500] or None
        not_passed_detail = None  # set only when a stop-retry rule admits the retry
        admitted_rule = None  # the rule that admitted it (re-read in the writing transaction)
        refusals: dict[str, str] = {}  # rule -> closed refusal code, recorded once per attempt
        not_passed = failure_class  # what a refused stop-retry rule leaves the attempt with
        if failure_class in SALAD_NOT_PASSED_CLASSES and status == "failed_permanent":
            if spec_stage.retry.retry_salad_stopped_no_output:
                # ADR 0278 (opt-in): a not-passed run the provider confirmed stopped, with nothing
                # kept and a stop that was not the stage's own, is infrastructure retried below
                # within ``retry.infra_retries``; any unmet condition keeps the class.
                # Advisory read (a snapshot, no write lock); re-read in the writing transaction.
                with self.store.runner_read() as connection:
                    refusal = stopped_no_output_refusal(connection, attempt, detail)
                if refusal is None:
                    admitted_rule = STOPPED_NO_OUTPUT_RULE
                    not_passed_detail = detail
                    status = "failed_transient"
                    failure_class = INFRA_SALAD_STOPPED_NO_OUTPUT
                    detail = stopped_no_output_detail(detail)
                else:
                    refusals[STOPPED_NO_OUTPUT_RULE] = refusal
            if admitted_rule is None:
                # v0.149.0 (not opt-in): a run control itself fenced on a lease lapse, whose
                # guardian records positively show nothing ran. Same class, same re-read.
                with self.store.runner_read() as connection:
                    refusal = control_fence_nothing_ran_refusal(connection, attempt, detail)
                if refusal is None:
                    admitted_rule = CONTROL_FENCE_RULE
                    not_passed_detail = detail
                    status = "failed_transient"
                    failure_class = INFRA_SALAD_STOPPED_NO_OUTPUT
                    detail = control_fence_retry_detail(detail)
                else:
                    refusals[CONTROL_FENCE_RULE] = refusal
            if admitted_rule is None:
                # ADR 0328 (not opt-in): a reported custody failure with no exit code, nothing
                # kept and no guardian-side evidence is resubmitted at most twice per stage,
                # within ``retry.infra_retries``, the attempt numbers and the campaign budget.
                with self.store.runner_read() as connection:
                    refusal = self._custody_resubmit_refusal(connection, spec_stage, attempt)
                if refusal is None:
                    admitted_rule = CUSTODY_RESUBMIT_RULE
                    not_passed_detail = detail
                    status = "failed_transient"
                    failure_class = INFRA_SALAD_CUSTODY_UNEXPLAINED
                    detail = custody_resubmit_detail(detail)
                elif refusal != NOT_CUSTODY_SHAPE:
                    refusals[CUSTODY_RESUBMIT_RULE] = refusal
        infra = self._infra_failure(
            ctx,
            stage["stage_key"],
            spec_stage,
            attempt,
            attempt["exit_code"],
            status,
            failure_class,
        )
        if infra is not None:
            status, failure_class, detail = infra
        elif status == "failed_permanent" and self._class_fallback(
            ctx, stage["stage_key"], spec_stage, attempt, "failed"
        ):
            return True
        elif (
            failure_class == INFRA_ALLOCATION_TIMEOUT
            and status == "failed_transient"
            and self._allocation_timeout_fallback(ctx, stage["stage_key"], attempt, detail)
        ):
            return True
        elif failure_class == INFRA_ALLOCATION_TIMEOUT and status == "failed_transient":
            status, detail = self._placement_failure(
                ctx, stage["stage_key"], spec_stage, attempt, detail
            )
        elif failure_class in PLACEMENT_RETRY_CLASSES and status == "failed_transient":
            # The provider's own move without a custody word, a placed machine that never got
            # going before the route limit, or a stop the Salad safety plane made for its own
            # health (``infra_salad_safety_stop``): spends one infra retry; with none left the
            # attempt (and so the stage) fails permanently under the same class.
            status, detail = self._placement_failure(
                ctx, stage["stage_key"], spec_stage, attempt, detail
            )
            if status == "failed_permanent" and self._class_fallback(
                ctx, stage["stage_key"], spec_stage, attempt, "failed"
            ):
                # No infra retry left: the class/profile fallback decides exactly as for any
                # other failed run (it refuses a run that started, recording its stop).
                return True
        elif failure_class == SALAD_INTERRUPTED and status == "failed_transient":
            # Spends one infra retry; with none left the attempt (and so the stage) fails
            # permanently under the same class. The salvaged checkpoint, if custody holds one,
            # is recorded first (once, idempotently) so a replay after a crash never loses it.
            self._record_interrupted_checkpoint(ctx, stage["stage_key"], spec_stage, attempt)
            status, detail = self._placement_failure(
                ctx, stage["stage_key"], spec_stage, attempt, detail
            )
        if (
            failure_class in (INFRA_SALAD_STOPPED_NO_OUTPUT, INFRA_SALAD_CUSTODY_UNEXPLAINED)
            and not_passed_detail is not None
        ):
            # The refusal is read again in the transaction that writes the attempt (AGENTS.md):
            # if anything it reads changed since, the attempt keeps its class.
            if admitted_rule == CUSTODY_RESUBMIT_RULE:

                def recheck(connection, attempt, _detail):
                    return self._custody_resubmit_refusal(connection, spec_stage, attempt)

            elif admitted_rule == STOPPED_NO_OUTPUT_RULE:
                recheck = stopped_no_output_refusal
            else:
                recheck = control_fence_nothing_ran_refusal
            self.warm_emit_index(ctx, STOP_RETRY_REFUSED_EVENT)
            with self.store.runner_connection() as connection:
                refusal = recheck(connection, attempt, not_passed_detail)
                if refusal is not None:
                    status, failure_class = "failed_permanent", not_passed
                    detail = not_passed_detail
                    self._record_stop_retry_refused(
                        connection, ctx, stage["stage_key"], attempt, {admitted_rule: refusal}
                    )
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt["id"],),
                    status=status,
                    failure_class=failure_class,
                    failure_detail=detail,
                )
            return True
        if refusals and failure_class in SALAD_NOT_PASSED_CLASSES:
            self.warm_emit_index(ctx, STOP_RETRY_REFUSED_EVENT)
            with self.store.runner_connection() as connection:
                self._record_stop_retry_refused(
                    connection, ctx, stage["stage_key"], attempt, refusals
                )
                self._touch(
                    connection,
                    "campaign_stage_attempts",
                    "id=?",
                    (attempt["id"],),
                    status=status,
                    failure_class=failure_class,
                    failure_detail=detail,
                )
            return True
        self._set_attempt(
            attempt["id"], status=status, failure_class=failure_class, failure_detail=detail
        )
        return True

    @staticmethod
    def _custody_resubmit_refusal(
        connection: sqlite3.Connection, spec_stage: NormalStage, attempt: Mapping[str, Any]
    ) -> str | None:
        """ADR 0328: ``custody_resubmit_refusal`` with this stage's approved bounds (its whole
        hold as the worst case of one more attempt, its infra retries, the attempt numbers)."""
        return custody_resubmit_refusal(
            connection,
            attempt,
            hold_cents=spec_stage.max_exposure_cents,
            infra_retries=spec_stage.retry.infra_retries,
            attempt_numbers=MAX_ATTEMPT_NUMBERS,
        )

    def _record_stop_retry_refused(
        self,
        connection: sqlite3.Connection,
        ctx: _Ctx,
        key: str,
        attempt: Mapping[str, Any],
        refusals: Mapping[str, str],
    ) -> None:
        """One ``campaign.salad_stop_retry_refused`` event per attempt naming the rule and the
        closed code that kept its not-passed class (the last rule tried; all codes kept)."""
        rule, code = list(refusals.items())[-1]
        self._emit_once_in(
            connection,
            ctx,
            STOP_RETRY_REFUSED_EVENT,
            {"stage_key": key, "attempt": attempt["attempt"]},
            {"rule": rule, "code": code, "codes": dict(refusals)},
        )

    def _record_interrupted_checkpoint(
        self, ctx: _Ctx, key: str, spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> None:
        """``interrupted_checkpointed``: the digest and size of the checkpoint custody salvaged
        from an interrupted attempt, recorded once. Nothing else of the attempt is accepted."""
        with self.store.runner_connection() as connection:
            found = salvaged_checkpoint(connection, ctx.campaign, spec_stage, attempt)
            if found is None:
                return
            # The image the interrupted attempt was placed with (its grant), never the spec
            # stage's: None (unknown) is kept as such and refuses any resume (fail closed).
            image = placed_image(connection, ctx.campaign, attempt)
            self._emit_once_in(
                connection,
                ctx,
                CHECKPOINT_EVENT,
                {"stage_key": key, "attempt": attempt["attempt"]},
                {
                    "outcome": "interrupted_checkpointed",
                    "spec_digest": ctx.campaign["spec_digest"],
                    "image": image,
                    "digest": found.digest,
                    "bytes": found.bytes,
                    "input": found.to_json(),
                },
            )

    def _allocation_timeout_fallback(
        self, ctx: _Ctx, key: str, attempt: Mapping[str, Any], observed_detail: str | None
    ) -> bool:
        """The one exception to ADR 0169 point 3: an observed ``infra_allocation_timeout`` of a
        CPU Salad stage whose group was started but never got an instance moves the stage to its
        next CPU profile (the spec alternates, then the operator chain), recorded as one
        ``campaign.salad_profile_switched`` event (reason ``allocation_timeout``) in the SAME
        transaction as the attempt's ``failed_transient`` / ``infra_allocation_timeout``
        transition. True when it did; False changes nothing (today's infrastructure retry path).

        Fails closed: only a stage that names one provider (no alternate or reroute candidates:
        placement would otherwise send the next attempt elsewhere), whose fallback gate reads
        (``reads_fallback``), with a class fallback left (``retry.max_class_fallbacks`` counts
        pre-start moves and these together), on a running campaign, with the provider's proof
        (``allocation_timeout_evidence``) and a covered CPU next profile. The attempt still counts
        as an infrastructure attempt (``infra_retries``) exactly as today, so the worst case
        ``max_attempts + infra_retries + max_class_fallbacks`` stays an upper bound. Settlement is
        untouched: the attempt already settled at its hold (``guardian_bounded_hold``)."""
        base = ctx.spec.stage(key)
        if base.has_candidates or base.retry.max_class_fallbacks < 1:
            return False
        if not class_fallback.enabled(base, placement_candidates(base)):
            return False
        if not salad_fallback.reads_fallback(base) or self._stopping(ctx):
            return False
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            if fresh is None or fresh["status"] != "reconciled":
                return False
            if (fresh["provider_id"] or base.provider) != base.provider:
                return False
            number = int(fresh["attempt"])
            rows = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
                "AND id<>?",
                (ctx.campaign["id"], key, attempt["id"]),
            ).fetchall()
            moves = salad_fallback.timeout_moves(connection, ctx.campaign, key)
            used = class_fallback.prestart_attempts(rows) + sum(1 for n in moves if n != number)
            if used >= base.retry.max_class_fallbacks:
                return False
            outcome = salad_fallback.allocation_timeout_move(
                self, ctx, key, base, dict(fresh), connection
            )
            if outcome != salad_fallback.MOVED:
                return False
            base_detail = observed_detail or "allocation_timeout: no instance was allocated"
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="failed_transient",
                failure_class=INFRA_ALLOCATION_TIMEOUT,
                failure_detail=(
                    f"{base_detail}; moved to the next profile, class fallback "
                    f"{used + 1} of {base.retry.max_class_fallbacks}"
                )[:500],
            )
        self._actions.append(f"allocation_timeout_fallback:{key}:{number}")
        return True

    def _class_fallback(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        attempt: Mapping[str, Any],
        path: str,
        connection: sqlite3.Connection | None = None,
        settled: int | None = None,
    ) -> bool:
        """ADR 0060 addendum: record a failed attempt that provably never started and settled
        at zero as ``prestart_no_spend``, so the stage is placed again on its next eligible
        class or candidate (for a Salad stage with alternates, its next listed profile with a
        ``campaign.salad_profile_switched`` event). True when it did. The attempt transition
        and its events commit together (in ``connection`` when the caller has one open); a
        provider without the proof, any amount other than zero, or a stage without alternates
        changes nothing. A next profile that is not covered records one stop event and returns
        False (the stage is then held, never moved)."""
        base = ctx.spec.stage(key)
        if not class_fallback.enabled(base, placement_candidates(base)):
            return False
        try:
            provider = self._provider(spec_stage)
        except KeyError:
            return False

        def apply(connection: sqlite3.Connection) -> bool:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            if fresh is None:
                return False
            amount = fresh["settled_cents"] if settled is None else settled
            code = class_fallback.reason(provider, connection, fresh, amount)
            if code is None:
                return False
            pid = fresh["provider_id"] or spec_stage.provider
            rows = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
                "AND id<>?",
                (ctx.campaign["id"], key, attempt["id"]),
            ).fetchall()
            # ADR 0151 / ADR 0169: a Salad candidate that lists alternate profiles (then the
            # operator's fallback chain) moves to its next profile, recorded as a switch event in
            # this same transaction. Past the
            # bound nothing is recorded: the stage fails ``class_fallback_exhausted``.
            approved = self._on_candidate(base, pid) if base.has_candidates else base
            # Allocation-timeout moves share the bound with pre-start moves (none: unchanged).
            used = class_fallback.prestart_attempts(rows) + len(
                salad_fallback.timeout_moves(connection, ctx.campaign, key)
            )
            if salad_fallback.reads_fallback(approved) and used < base.retry.max_class_fallbacks:
                outcome = salad_fallback.prestart_move(
                    self, ctx, key, approved, fresh, code, connection
                )
                if outcome == salad_fallback.PROFILE_NOT_APPROVED:
                    return False  # held for a person (one stop event), never moved
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="failed_transient",
                failure_class=class_fallback.PRESTART_NO_SPEND,
                failure_detail=code,
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                class_fallback.EVENT,
                class_fallback.payload(
                    fresh,
                    pid,
                    class_fallback.failures(rows, base.provider).get(pid, 0),
                    code,
                    path,
                    used + 1,
                    base.retry.max_class_fallbacks,
                ),
            )
            return True

        if connection is not None:
            moved = apply(connection)
        else:
            with self.store.runner_connection() as own:
                moved = apply(own)
        if moved:
            self._actions.append(f"class_fallback:{key}:{attempt['attempt']}")
        return moved

    def _infra_failure(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        attempt: dict[str, Any],
        exit_code: int | None,
        status: str,
        failure_class: str,
        connection: sqlite3.Connection | None = None,
        stop: tuple[str, float] | None = None,
    ) -> tuple[str, str, str] | None:
        """Reclassify a confirmed exit that the infrastructure caused (ADR 0058), or a stop on
        a resource limit its own metric reported (``stop``, ADR 0067).

        Only a recorded exit code the spec names as infrastructure (default 137: the engine
        or the kernel's out-of-memory killer ended the container) on an attempt that would
        otherwise be a permanent undeclared-exit failure qualifies, and only when the spec
        enabled infrastructure retries. A declared transient code, a task failure, a refused
        step and every budget or policy refusal keep their own class. Both the observation
        path and the confirmed-exit path (ADR 0053) come here. ``connection`` is the caller's
        open transaction, if any. Returns ``None`` when nothing changes; when the bound is
        spent a kill stays a permanent failure and says so, once, on the timeline, and a stop
        metric is accepted as the result it recorded (ADR 0067: a spent bound never turns a
        success into a failure), with the same event naming the metric."""
        limit = spec_stage.retry.infra_retries
        if limit < 1:
            return None
        if stop is None and (
            status != "failed_permanent"
            or failure_class != "undeclared_exit_code"
            or exit_code is None
            or exit_code not in spec_stage.retry.infra_exit_codes
        ):
            return None
        sql = (
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
            "ORDER BY attempt"
        )
        params = (ctx.campaign["id"], key)
        if connection is not None:
            used = infra_attempts(connection.execute(sql, params).fetchall())
        else:
            used = infra_attempts(self._rows(sql, params))
        if used >= limit:
            exhausted = {"attempt": attempt["attempt"], "exit_code": exit_code}
            exhausted["infra_retries_max"] = limit
            exhausted |= retry_reason(INFRA_RETRIES_EXHAUSTED)
            if stop is not None:
                exhausted["resource_limit_metric"] = stop[0]
            if connection is not None:
                self._emit_once_in(
                    connection,
                    ctx,
                    "campaign.stage_infra_retries_exhausted",
                    {"stage_key": key},
                    exhausted,
                )
            else:
                self.emit_once(
                    ctx, "campaign.stage_infra_retries_exhausted", {"stage_key": key}, exhausted
                )
            return None
        if stop is not None:
            return (
                "failed_transient",
                INFRA_RESOURCE_LIMIT,
                f"stopped on a resource limit ({stop[0]}={stop[1]:g}); "
                f"infrastructure failure, retry {used + 1} of {limit} allowed"[:500],
            )
        allowed = f"infrastructure failure, retry {used + 1} of {limit} allowed"
        return (
            "failed_transient",
            INFRA_CONTAINER_KILLED,
            f"exit_code:{exit_code}; {allowed}"[:500],
        )

    def _placement_failure(
        self,
        ctx: _Ctx,
        key: str,
        spec_stage: NormalStage,
        attempt: dict[str, Any],
        observed_detail: str | None = None,
    ) -> tuple[str, str]:
        """``(status, detail)`` for an attempt the provider could not place (no instance was
        ever allocated): a retryable infrastructure failure within ``retry.infra_retries``, which
        placement may send to another approved candidate; with no retries left or enabled it
        fails permanently, never retried and never a scientific retry. Each retry is a new
        attempt with its own hold, so the campaign budget and project limits still bound it."""
        limit = spec_stage.retry.infra_retries
        used = infra_attempts(
            self._rows(
                "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=? "
                "ORDER BY attempt",
                (ctx.campaign["id"], key),
            )
        )
        base = (
            observed_detail
            or attempt["failure_detail"]
            or "allocation_timeout: no instance was allocated"
        )
        if limit < 1 or used >= limit:
            self.emit_once(
                ctx,
                "campaign.stage_infra_retries_exhausted",
                {"stage_key": key},
                {
                    "attempt": attempt["attempt"],
                    "infra_retries_max": limit,
                    **retry_reason(INFRA_RETRIES_EXHAUSTED),
                },
            )
            return "failed_permanent", f"{base}; no infrastructure retry left ({used} of {limit})"[
                :500
            ]
        return (
            "failed_transient",
            f"{base}; infrastructure failure, retry {used + 1} of {limit} allowed"[:500],
        )

    # -- lineage --------------------------------------------------------------------

    def _node_for(self, project_id: str, sha: str) -> str | None:
        row = self._one(
            "SELECT id FROM artifact_lineage_nodes WHERE project_id=? AND sha256=?",
            (project_id, sha),
        )
        return row["id"] if row else None

    def _edge_exists(self, child: str, parent: str) -> bool:
        return (
            self._one(
                """SELECT 1 FROM artifact_lineage_edges WHERE child_node_id=? AND parent_node_id=?
                AND relation='derived_from'""",
                (child, parent),
            )
            is not None
        )

    def _edge_step_done(self, ctx: _Ctx, key: str, attempt: dict[str, Any], ordinal: int) -> bool:
        with self.store.runner_connection() as connection:
            return (
                self.steps.completed(
                    connection,
                    ctx.campaign["id"],
                    key,
                    attempt["attempt"],
                    "record_lineage_edge",
                    ordinal,
                )
                is not None
            )

    def _skip_cyclic_edge(
        self,
        ctx: _Ctx,
        key: str,
        attempt: dict[str, Any],
        ordinal: int,
        child: tuple[str, str],
        parent: tuple[str, str],
    ) -> bool:
        """True when the edge would close a loop: it is left out and the warning recorded once.

        ``child`` and ``parent`` are (node id, sha256). Nodes are content-addressed, so an output
        that passes one input through is that input's node, and an edge from it to an input
        derived from it is a loop; the stage already ran, so that is a warning, not a refusal.
        Edges are append-only: a replay after a crash reaches the same answer, and the event is
        written once. A pending intent of the slot (refused by a concurrent edge, or held by an
        earlier build) committed nothing and is abandoned with the warning, so nothing waits
        for it."""
        project = ctx.campaign["project_id"]
        with self.store.runner_read() as connection:
            if not edge_would_cycle(connection, project, child[0], parent[0]):
                return False
        self.warm_emit_index(ctx, LINEAGE_CYCLE_EVENT)
        with self.store.runner_connection() as connection:
            self._hold_lease(connection)
            if not edge_would_cycle(connection, project, child[0], parent[0]):
                return False
            recorded = self._emit_once_in(
                connection,
                ctx,
                LINEAGE_CYCLE_EVENT,
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "child_node_id": child[0],
                    "parent_node_id": parent[0],
                },
                {
                    "relation": "derived_from",
                    "code": LINEAGE_CYCLE_CODE,
                    "child_sha256": child[1],
                    "parent_sha256": parent[1],
                },
            )
            connection.execute(
                """UPDATE campaign_step_intents SET status='abandoned', completed_at=?
                WHERE campaign_id=? AND stage_key=? AND attempt=? AND step='record_lineage_edge'
                AND (ordinal % ?) = ? AND status='pending'""",
                (
                    _iso(self.now()),
                    ctx.campaign["id"],
                    key,
                    attempt["attempt"],
                    GENERATION_WIDTH,
                    ordinal,
                ),
            )
        if recorded:
            log.warning(
                "campaign %s stage %s: %s child=%s parent=%s",
                ctx.campaign["id"],
                key,
                LINEAGE_CYCLE_CODE,
                child[0],
                parent[0],
            )
        return True

    def _lineage(
        self, ctx: _Ctx, stage: dict[str, Any], spec_stage: NormalStage, attempt: dict[str, Any]
    ) -> bool:
        key = stage["stage_key"]
        project = ctx.campaign["project_id"]
        manifest = self._one(
            "SELECT artifacts_json FROM artifact_manifests WHERE id=?", (attempt["manifest_id"],)
        )
        outputs = sorted(
            (json.loads(manifest["artifacts_json"]) if manifest else []),
            key=lambda item: item["relative_path"],
        )
        inputs: list[tuple[str, str, str | None, str]] = []  # (label, sha, artifact_id, kind)
        for source in sorted(spec_stage.inputs, key=lambda item: item.name):
            if source.kind == "snapshot":
                inputs.append((f"{source.name}", source.digest, None, "dataset"))
            elif source.kind == "artifact":
                # The node that produced the pinned output already exists (same project).
                inputs.append((f"{source.name}", source.sha256, None, "other"))
            elif source.kind == "artifact_folder":
                for _output, path, sha256 in sorted(source.files, key=lambda f: f[1]):
                    inputs.append((f"{source.name}/{path}", sha256, None, "other"))
            elif source.kind == "public_artifact":
                for name, _url, sha256, _max in source.public_files:
                    inputs.append((f"{source.name}/{name}", sha256, None, "other"))
            else:
                upstream = self._upstream_manifest(ctx, source.stage)
                listed = {e["relative_path"]: e for e in json.loads(upstream["artifacts_json"])}
                for path in sorted(source.paths):
                    inputs.append((f"{source.stage}/{path}", listed[path]["sha256"], None, "other"))
        ordinal = 0
        node_ids: dict[str, str] = {}
        plan: list[tuple[str, dict[str, Any]]] = []
        hold = self._verified_hold(ctx, key, spec_stage, attempt["attempt"])
        for label, sha, _artifact, kind in inputs:
            plan.append(
                (
                    sha,
                    {
                        "kind": kind,
                        "sha256": sha,
                        "label": label[:200],
                        "origin": "external_import",
                        "source_uri": None,
                    },
                )
            )
        for item in outputs:
            plan.append(
                (
                    item["sha256"],
                    {
                        "kind": "other",
                        "sha256": item["sha256"],
                        "label": f"{key}/{item['relative_path']}"[:200],
                        "origin": "tessera_attempt",
                        "artifact_id": item["id"],
                        "producing_attempt_id": attempt["admitted_attempt_id"],
                        "operation_id": attempt["operation_id"],
                    },
                )
            )
        for sha, body in plan:
            existing = node_ids.get(sha) or self._node_for(project, sha)
            if existing is None:
                result = self._step(
                    ctx,
                    key,
                    attempt["attempt"],
                    "register_lineage_node",
                    ordinal,
                    lambda b=body: ({"project_id": project}, b),
                    hold=hold,
                )
                existing = result.response["id"]
            node_ids[sha] = existing
            ordinal += 1
        edge_ordinal = 0
        for item in outputs:
            for _label, sha, _artifact, _kind in inputs:
                child, parent = node_ids[item["sha256"]], node_ids[sha]
                if child == parent or edge_ordinal >= MAX_LINEAGE_EDGES:
                    continue
                exists = self._edge_exists(child, parent)
                if exists and not self._edge_step_done(ctx, key, attempt, edge_ordinal):
                    # Content-addressed nodes: a rerun with identical bytes repeats an edge.
                    edge_ordinal += 1
                    continue
                # A skipped edge keeps its slot, so every other edge's ordinal is stable.
                edge = (edge_ordinal, (child, item["sha256"]), (parent, sha))
                edge_ordinal += 1
                if not exists and self._skip_cyclic_edge(ctx, key, attempt, *edge):
                    continue
                try:
                    self._step(
                        ctx,
                        key,
                        attempt["attempt"],
                        "record_lineage_edge",
                        edge[0],
                        lambda c=child, p=parent: (
                            {"project_id": project},
                            {
                                "child_node_id": c,
                                "parent_node_id": p,
                                "relation": "derived_from",
                                "rationale": f"Output of campaign {ctx.campaign['id']} stage "
                                f"{key} attempt {attempt['attempt']}",
                            },
                        ),
                        hold=hold,
                    )
                except (StepFailed, StepHeld):
                    # Another writer's edge may have closed the loop since the check above; the
                    # graph, not the error text, decides. Any other refusal keeps its handling.
                    if not self._skip_cyclic_edge(ctx, key, attempt, *edge):
                        raise
        # Success and the output index rows commit together.
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="succeeded",
            )
            if attempt["manifest_id"] is not None:
                write_io(
                    connection,
                    ctx.campaign,
                    key,
                    attempt["id"],
                    "output",
                    output_entries(connection, ctx.campaign, spec_stage, attempt["manifest_id"]),
                    _iso(self.now()),
                )
        return True

    # -- unwinding authority (failure, cancel) --------------------------------------

    def _unwind_failed(self, ctx: _Ctx, key: str) -> None:
        """Revoke and reconcile any grant left behind by a permanently failed attempt."""
        for attempt in self._attempts(ctx, key):
            if (
                attempt["status"] == "failed_permanent"
                and attempt["grant_id"] is not None
                and attempt["settled_cents"] is None
            ):
                try:
                    self._unwind_attempt(ctx, key, attempt)
                except (StepFailed, _Waiting):
                    continue

    def _unwind_attempt(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """Drive one attempt's authority to reconciled; True when nothing is outstanding.

        Routed through the stage's provider, never by whether an operation was recorded.
        """
        try:
            provider = self._provider(self._spec_stage(ctx, key))
        except KeyError:
            # Authority can only be unwound through its provider: stay open, never settle.
            raise StepFailed(
                "unwind", "provider_unavailable", "the attempt's provider is not registered"
            ) from None
        return provider.cancel(self, ctx, key, attempt)

    def _revoke(self, ctx: _Ctx, key: str, attempt: dict[str, Any], grant: dict[str, Any]) -> None:
        self._step(
            ctx,
            key,
            attempt["attempt"],
            "revoke_grant",
            0,
            lambda: ({"grant_id": grant["id"]}, {"expected_revision": grant["revision"]}),
        )

    def _drive_cancel(self, ctx: _Ctx) -> None:
        outstanding = False
        for entry in self._rows(
            "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=? ORDER BY topo_index",
            (ctx.campaign["id"],),
        ):
            key = entry["stage_key"]
            if entry["status"] == "pending":
                self._set_stage(ctx, key, status="cancelled")
            elif self._cancel_stage_attempts(ctx, key):
                outstanding = True
        if outstanding or self._budget <= 0:
            return
        if self._revoke_releases(ctx):
            return
        # ADR 0216: a ``blocked_unknown`` stage no longer holds the cancel back; its unknown
        # attempt keeps its hold, unsettled, and was made reduce-only above.
        self._finish(self._campaign(ctx.campaign["id"]), "cancelled")

    def _settle_reconciled_unknown(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """A cancelled campaign's unknown attempt whose grant a person already reconciled
        settles as the blocked drive would settle it (``failed_permanent``, or the retryable
        class with no retry since the campaign is cancelling); False while its settlement
        still waits for a charge (it is then held like any unknown attempt)."""
        try:
            cents, basis = self._settlement_for(self._spec_stage(ctx, key), attempt)
        except (_Waiting, KeyError):
            return False
        failure_class = (
            INFRA_RECONCILED_RETRYABLE
            if self._reconciled_retryable(ctx, attempt["grant_id"])
            else attempt["failure_class"]
        )
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND status='unknown'",
                (attempt["id"],),
                status="failed_permanent",
                failure_class=failure_class,
            )
            self._settle(connection, attempt["id"], cents, basis)
        return True

    def _hold_unknown_for_cancel(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """ADR 0216: a cancelled campaign's unknown attempt is made reduce-only and left at its
        hold: its provider's own stop (a Salad route is cancelled), then its grant revoked.
        Nothing is settled or released: the hold stays held, the attempt stays ``unknown`` and
        its grant open to a person's reconcile, and its stage is ``blocked_unknown`` without
        blocking the campaign. True while one of those reduce-only steps is still outstanding.
        A refused step is recorded once and does not hold the cancel back."""
        try:
            stop = getattr(self._provider(self._spec_stage(ctx, key)), "stop_unknown", None)
        except KeyError:
            stop = None
        grant = (
            None
            if attempt["grant_id"] is None
            else self._one("SELECT * FROM execution_grants WHERE id=?", (attempt["grant_id"],))
        )
        reconciled = grant is not None and grant["status"] == "reconciled"
        if reconciled and self._settle_reconciled_unknown(ctx, key, attempt):
            return False
        try:
            if stop is not None and stop(self, ctx, key, attempt):
                return True
            if grant is not None and grant["status"] == "active":
                self._revoke(ctx, key, attempt, grant)
                return True
        except StepFailed as error:
            self.emit_once(
                ctx,
                "campaign.cancel_unknown_step_refused",
                {"stage_key": key, "attempt": attempt["attempt"], "step": error.step},
                {"error_class": error.error_class},
            )
        except _Waiting:
            return True
        self.emit_once(
            ctx,
            "campaign.cancel_held_unknown",
            {"stage_key": key, "attempt": attempt["attempt"]},
            {
                "attempt_id": attempt["id"],
                "grant_id": attempt["grant_id"],
                "hold_cents": attempt["hold_cents"],
                "grant_status": None if grant is None else grant["status"],
                "settled": False,
            },
        )
        stage = self._stage_row(ctx, key)
        if stage["status"] not in TERMINAL_STAGE:
            self._set_stage(ctx, key, status="blocked_unknown")
        return False

    def _cancel_stage_attempts(self, ctx: _Ctx, key: str) -> bool:
        """Unwind this stage's attempts; True while any authority is still outstanding."""
        outstanding = False
        for attempt in self._attempts(ctx, key):
            settled = attempt["settled_cents"] is not None
            if attempt["status"] == "unknown":
                if self._auto_reconcile(ctx, key, attempt):
                    continue
                # ADR 0216: the cancel finishes past it, at its hold (reduce-only).
                if self._hold_unknown_for_cancel(ctx, key, attempt):
                    outstanding = True
                continue
            if attempt["grant_id"] is None:
                if attempt["status"] == "reserved":
                    self._cancel_unstarted(ctx, attempt)
                continue
            if settled:
                if attempt["status"] in ACTIVE_ATTEMPT:
                    self._set_attempt(attempt["id"], status="cancelled", failure_class="cancelled")
                continue
            try:
                done = self._unwind_attempt(ctx, key, attempt)
            except StepFailed as error:
                self._attempt_failed(ctx, key, attempt, error.error_class, error.detail)
                outstanding = True
                continue
            except _Waiting:
                outstanding = True
                continue
            if done and attempt["status"] in ACTIVE_ATTEMPT:
                self._set_attempt(attempt["id"], status="cancelled", failure_class="cancelled")
            elif not done:
                outstanding = True
        if not outstanding:
            stage = self._stage_row(ctx, key)
            if stage["status"] not in TERMINAL_STAGE:
                self._set_stage(ctx, key, status="cancelled")
        return outstanding

    def _revoke_releases(self, ctx: _Ctx) -> bool:
        """Revoke campaign-created active releases; True while one is still active."""
        # Each revoke is keyed to its release (the first attempt that owns it, ordinal 1; ordinal 0
        # is the in-stage replacement of an expiring release), never to list position.
        active = self._rows(
            """SELECT r.id, r.revision, (SELECT a.stage_key FROM campaign_stage_attempts a
                WHERE a.campaign_id=? AND a.release_id=r.id ORDER BY a.stage_key, a.attempt
                LIMIT 1) AS stage_key, (SELECT a.attempt FROM campaign_stage_attempts a
                WHERE a.campaign_id=? AND a.release_id=r.id ORDER BY a.stage_key, a.attempt
                LIMIT 1) AS attempt
            FROM snapshot_releases r WHERE r.status='active' AND
            EXISTS (SELECT 1 FROM campaign_stage_attempts a WHERE a.campaign_id=?
                    AND a.release_id=r.id) ORDER BY r.id""",
            (ctx.campaign["id"],) * 3,
        )
        for release in active:
            self._step(
                ctx,
                release["stage_key"],
                release["attempt"],
                "revoke_release",
                1,
                lambda r=release: ({"release_id": r["id"]}, {"expected_revision": r["revision"]}),
            )
        return bool(active)

    # -- automatic reconciliation of attempts that never started (ADR 0046) ---------

    def _auto_reconcile(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """Reconcile an unknown attempt shown to have never started; True when it was.

        The attempt becomes ``failed_transient``/``not_started`` with zero settlement, its
        grant is reconciled at zero and the stage is re-queued without using a scientific
        retry. Identical repeats are bounded: past ``MAX_AUTO_REQUEUES`` the attempt stays
        unknown for a person, with the repeat recorded as the reason."""
        with self.store.runner_connection() as connection:
            verdict = assess(connection, attempt, now=self.now())
        if verdict is None:
            # Not an ADR 0046 case; perhaps one whose provider claimed no create (ADR 0157).
            return self._auto_reconcile_unclaimed(ctx, key, attempt)
        others = [a for a in self._attempts(ctx, key) if a["id"] != attempt["id"]]
        repeats = repeat_count(others, verdict.reason)
        stage = self._stage_row(ctx, key)
        if repeats >= MAX_AUTO_REQUEUES or stage["attempts_used"] >= MAX_ATTEMPT_NUMBERS:
            reason = (
                f"not auto-reconciled: {verdict.reason} repeated {repeats + 1} times"
                if repeats >= MAX_AUTO_REQUEUES
                else "not auto-reconciled: attempt numbers are exhausted"
            )
            self.emit_once(
                ctx,
                "campaign.autoreconcile_stopped",
                {"stage_key": key, "attempt": attempt["attempt"]},
                {
                    "reason": reason,
                    "not_started_reason": verdict.reason,
                    "evidence_digest": verdict.digest,
                },
            )
            self._stage_unknown(ctx, key, reason)
            detail = (reason + "; a person must reconcile")[:500]
            if attempt["failure_detail"] != detail:
                self._set_attempt(attempt["id"], failure_detail=detail)
            return False
        return self._apply_not_started(ctx, key, attempt, verdict, repeats)

    def _apply_not_started(
        self, ctx: _Ctx, key: str, attempt: dict[str, Any], verdict: NotStarted, repeats: int
    ) -> bool:
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            again = assess(connection, fresh, now=self.now())
            if again is None or again.reason != verdict.reason:
                return False
            self._hold_lease(connection)
            now = _iso(self.now())
            actor = self._actor_principal(connection, ctx.campaign["id"])
            grant = connection.execute(
                "SELECT * FROM execution_grants WHERE id=?", (fresh["grant_id"],)
            ).fetchone()
            # The shared reconcile accounting (ADR 0048); a zero-exposure grant moves no hold.
            if (
                grant["max_exposure_cents"] != 0
                or grant["status"] not in ("active", "cancel_requested")
                or reconcile_grant_row(
                    connection, grant, settlement_cents=0, principal_id=actor, now=now
                )
                is None
            ):
                return False
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="failed_transient",
                failure_class=NOT_STARTED,
                failure_detail=verdict.detail[:500],
            )
            self._settle(
                connection,
                attempt["id"],
                0,
                "unclaimed_zero",
                {"not_started": {"reason": verdict.reason, "evidence_digest": verdict.digest}},
            )
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                (ctx.campaign["id"], key),
                status="preparing",
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "execution.not_started_grant_reconciled",
                {
                    "grant_id": grant["id"],
                    "operation_ids": verdict.evidence["operation_ids"],
                    "settlement_cents": 0,
                    "launch_error_reported_by_worker": True,
                    "provider_termination_inferred": False,
                    "operational_only": True,
                },
                task_id=grant["task_id"],
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.attempt_not_started",
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "grant_id": grant["id"],
                    "reason": verdict.reason,
                    "evidence_digest": verdict.digest,
                    "settlement_cents": 0,
                    "released_hold_cents": 0,
                    "consumed_scientific_retry": False,
                    "identical_repeats": repeats + 1,
                    "automatic": True,
                    "is_evidence": False,
                },
                task_id=grant["task_id"],
            )
            current = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            if current["status"] in STUCK_CAMPAIGN:
                record_slot_freed(
                    connection,
                    current,
                    fresh,
                    reason=NOT_STARTED_EVIDENCE,
                    trigger="stuck_campaign_reconcile",
                    record_event=self.store.record_runner_event,
                    grant_id=grant["id"],
                )
        self._actions.append(f"not_started:{key}:{attempt['attempt']}:{verdict.reason}")
        return True

    # -- automatic reconciliation of attempts with no claimed provider create (ADR 0157) --

    def _attempt_provider(self, ctx: _Ctx, key: str, attempt: Mapping[str, Any]) -> Any:
        """The provider the attempt ran on, or None when it is not registered."""
        with self.store.runner_connection() as connection:
            row = self._attempt_context(connection, attempt["id"])
        provider_id = None if row is None else row["resolved_provider_id"]
        if provider_id is None:
            try:
                provider_id = self._spec_stage(ctx, key).provider
            except KeyError:
                return None
        return self._provider_or_none(provider_id)

    def _unclaimed_refused(
        self, ctx: _Ctx, key: str, attempt: Mapping[str, Any], refused: Refused
    ) -> bool:
        """Record once why this attempt keeps the human path; always False."""
        if refused.reason == "attempt_not_unknown":
            return False
        self.emit_once(
            ctx,
            "campaign.unclaimed_autoreconcile_refused",
            {
                "stage_key": key,
                "attempt": attempt["attempt"],
                "reason": refused.reason,
                "provider_reason": refused.provider_reason,
            },
            {"attempt_id": attempt["id"], "readable": refused.readable},
        )
        return False

    def _auto_reconcile_unclaimed(self, ctx: _Ctx, key: str, attempt: dict[str, Any]) -> bool:
        """Reconcile an unknown attempt whose provider proves no create was claimed.

        The same zero reconcile a person runs through the operator route: the grant is revoked
        through the delegated step if still active, then in one transaction the guards are
        re-read, the grant is reconciled at zero (its hold released), the attempt settles
        ``unclaimed_zero`` as ``not_started`` and the stage is re-queued under its own caps.
        Bounded per campaign by ``unclaimed_autoreconcile_limit``; past it, or when any guard
        fails, the attempt stays unknown for a person with the reason recorded."""
        provider = self._attempt_provider(ctx, key, attempt)
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            if fresh is None:
                return False
            verdict = assess_unclaimed(connection, fresh, ctx.campaign, provider)
            limited = self._unclaimed_limit(connection, ctx, key)
            # The owner's ``reconcile-unclaimed-attempts`` request for exactly this evidence
            # lifts only the per-campaign automatic limit; every guard still holds.
            asked = (
                None
                if isinstance(verdict, Refused)
                else unclaimed_requested(connection, ctx.campaign, attempt["id"], verdict.digest)
            )
        if isinstance(verdict, Refused):
            return self._unclaimed_refused(ctx, key, attempt, verdict)
        reason, used, limit = limited
        if reason is not None and asked is None:
            # Re-admission itself stays under the stage's own caps (attempt numbers, retries).
            self.emit_once(
                ctx,
                "campaign.autoreconcile_stopped",
                {"stage_key": key, "attempt": attempt["attempt"], "kind": "unclaimed"},
                {
                    "reason": reason,
                    "limit": limit,
                    "used": used,
                    "evidence_digest": verdict.digest,
                },
            )
            return False
        grant = self._one("SELECT * FROM execution_grants WHERE id=?", (attempt["grant_id"],))
        assert grant is not None
        if grant["status"] == "active":
            # The platform's own reduce-only revoke, as the unwind of any attempt runs it.
            try:
                self._revoke(ctx, key, attempt, grant)
            except StepFailed:
                return self._unclaimed_refused(ctx, key, attempt, Refused("revoke_refused"))
        applied = self._apply_unclaimed(ctx, key, attempt, verdict, provider)
        if isinstance(applied, Refused):
            return self._unclaimed_refused(ctx, key, attempt, applied)
        return applied

    def _unclaimed_limit(
        self, connection: sqlite3.Connection, ctx: _Ctx, key: str
    ) -> tuple[str | None, int, int]:
        """``(reason, used, limit)``; ``reason`` is None while another automatic unclaimed
        reconcile is allowed. ADR 0216: ``unclaimed_autoreconcile_limit`` bounds each stage, and
        the campaign's bound is that times its stage count (0 still disables), so one stage's
        repeats cannot use up its siblings' share and a large campaign is not stopped by the
        same zero-spend evidence a small one may apply."""
        per_stage = self.unclaimed_autoreconcile_limit
        limit = per_stage * max(1, len(ctx.spec.stages))
        used = automatic_count(connection, ctx.campaign)
        if per_stage == 0:
            return "not auto-reconciled: automatic unclaimed reconcile is disabled", used, 0
        if used >= limit:
            return f"not auto-reconciled: {used} of {limit} automatic reconciles used", used, limit
        stage_used = automatic_count(connection, ctx.campaign, key)
        if stage_used >= per_stage:
            return (
                f"not auto-reconciled: {stage_used} of {per_stage} automatic reconciles used "
                "by this stage",
                used,
                limit,
            )
        return None, used, limit

    def _apply_unclaimed(
        self,
        ctx: _Ctx,
        key: str,
        attempt: dict[str, Any],
        verdict: Unclaimed,
        provider: Any,
    ) -> bool | Refused:
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            again = assess_unclaimed(connection, fresh, ctx.campaign, provider)
            if isinstance(again, Refused):
                return again
            if again.digest != verdict.digest:
                return False  # the records moved: judge them afresh next tick
            asking = unclaimed_request(connection, ctx.campaign, attempt["id"], again.digest)
            asked = None if asking is None else asking["requested_by_principal_id"]
            # ADR 0295 addendum: a request control's stuck step made is still automatic.
            by_step = asking is not None and asking.get("automatic") is True
            if asked is None and self._unclaimed_limit(connection, ctx, key)[0] is not None:
                return False
            grant = connection.execute(
                "SELECT * FROM execution_grants WHERE id=? AND project_id=?",
                (fresh["grant_id"], ctx.campaign["project_id"]),
            ).fetchone()
            if grant is None or grant["status"] != "cancel_requested":
                return False  # the operator route's own prerequisite: a revoked grant
            self._hold_lease(connection)
            now = _iso(self.now())
            actor = self._actor_principal(connection, ctx.campaign["id"])
            # The operator route's accounting (ADR 0048 shared reconcile), at zero.
            revision = reconcile_grant_row(
                connection, grant, settlement_cents=0, principal_id=actor, now=now
            )
            if revision is None:
                return Refused("ledger_inconsistent")
            provider.mark_unclaimed(connection, attempt["id"], now)
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status="failed_transient",
                failure_class=NOT_STARTED,
                failure_detail=verdict.detail[:500],
            )
            self._settle(
                connection,
                attempt["id"],
                0,
                "unclaimed_zero",
                {"unclaimed": {"proof": verdict.proof, "evidence_digest": verdict.digest}},
            )
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                (ctx.campaign["id"], key),
                status="preparing",
            )
            limits = connection.execute(
                "SELECT currency FROM execution_project_limits WHERE project_id=?",
                (grant["project_id"],),
            ).fetchone()
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "execution.grant_reconciled_unclaimed",
                {
                    "grant_id": grant["id"],
                    "operation_ids": verdict.evidence["operation_ids"],
                    "proof": verdict.proof,
                    "settlement_cents": 0,
                    "currency": None if limits is None else limits["currency"],
                    "automatic": asked is None or by_step,
                    **({} if asked is None else {"requested_by_principal_id": asked}),
                    **({"requested_by": asking.get("requested_by")} if by_step else {}),
                    "provider_termination_inferred": False,
                    "operational_only": True,
                },
                task_id=grant["task_id"],
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.attempt_unclaimed_reconciled",
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "grant_id": grant["id"],
                    "reason": "no_create_claimed",
                    "proof": verdict.proof,
                    "evidence_digest": verdict.digest,
                    "settlement_cents": 0,
                    "released_hold_cents": grant["max_exposure_cents"],
                    "consumed_scientific_retry": False,
                    "automatic": asked is None or by_step,
                    **({} if asked is None else {"requested_by_principal_id": asked}),
                    **({"requested_by": asking.get("requested_by")} if by_step else {}),
                    "is_evidence": False,
                },
                task_id=grant["task_id"],
            )
        self._actions.append(f"unclaimed:{key}:{attempt['attempt']}")
        return True

    # -- confirmed exit (ADR 0053) -------------------------------------------------

    def _resolve_exited_attempts(self, ctx: _Ctx) -> None:
        """Resolve this campaign's admitted, running or unknown attempts with a confirmed exit."""
        rows = self._rows(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND status IN "
            "('admitted','running','unknown') AND settled_cents IS NULL AND grant_id IS NOT NULL",
            (ctx.campaign["id"],),
        )
        for attempt in rows:
            try:
                self._resolve_exited(ctx, attempt)
            except (sqlite3.IntegrityError, Conflict):
                log.error("exited resolution rolled back for attempt %s", attempt["id"])
            except (StepFailed, frames.FrameRefused) as error:
                # One refused attempt (its transaction rolled back whole) must not abort the pass:
                # a cancel_requested campaign has to reach _drive_cancel. A settlement refusal is
                # recorded by _record_blocked_settlements; nothing is recorded again here.
                log.warning("exited resolution refused for attempt %s: %s", attempt["id"], error)

    def _resolve_exited(self, ctx: _Ctx, attempt: dict[str, Any]) -> bool:
        """Settle one attempt and release its grant and slot in one transaction; True when it did.

        Re-assessed inside the transaction under the runner lease, guarded on the grant's revision,
        so a repeat, a second sweep or a concurrent human reconcile leaves exactly one effect."""
        key = attempt["stage_key"]
        try:
            stage = self._spec_stage(ctx, key)
            codes = frozenset(stage.retry.transient_exit_codes)
            descriptor = self._provider(stage).descriptor
        except KeyError:
            return False
        free = descriptor.kind == "worker_grant" and not descriptor.billable
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            if fresh is None:
                return False
            verdict = assess_exited(
                connection,
                fresh,
                now=self.now(),
                transient_codes=codes,
                free_worker_grant=free,
                infra_exit_codes=frozenset(stage.retry.infra_exit_codes),
                infra_retries_enabled=stage.retry.infra_retries > 0,
                progress=self.upload_progress,
                approval_expires=_approval_expiry(ctx),
            )
            if verdict is None:
                return False
            self._hold_lease(connection)
            infra = self._infra_failure(
                ctx,
                key,
                stage,
                fresh,
                verdict.evidence["exit_code"],
                verdict.status,
                verdict.failure_class,
                connection,
            )
            if infra is not None:
                verdict = dataclasses.replace(
                    verdict,
                    status=infra[0],
                    failure_class=infra[1],
                    detail=f"{infra[2]}; resolved on the worker's confirmed exit"[:500],
                )
            now = _iso(self.now())
            grant = connection.execute(
                "SELECT * FROM execution_grants WHERE id=?", (fresh["grant_id"],)
            ).fetchone()
            actor = self._actor_principal(connection, ctx.campaign["id"])
            if (
                release_grant(connection, grant, cents=verdict.cents, principal_id=actor, now=now)
                is None
            ):
                return False
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=?",
                (attempt["id"],),
                status=verdict.status,
                failure_class=verdict.failure_class,
                failure_detail=verdict.detail,
                **(
                    {}
                    if verdict.evidence["exit_code"] is None
                    else {
                        "exit_code": verdict.evidence["exit_code"],
                        "run_receipt_digest": verdict.evidence["run_receipt_digest"],
                    }
                ),
            )
            self._settle(
                connection,
                attempt["id"],
                verdict.cents,
                verdict.basis,
                {"exit_resolved": {"evidence_digest": verdict.digest, **verdict.evidence}},
            )
            self._touch(
                connection,
                "campaign_stages",
                "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                (ctx.campaign["id"], key),
                status="preparing",
            )
            payload = {
                "grant_id": grant["id"],
                "operation_id": verdict.evidence["operation_id"],
                "settlement_cents": verdict.cents,
                "released_hold_cents": verdict.evidence["hold_cents"],
                "observation_cursor": verdict.evidence["observation_cursor"],
                "provider_termination_inferred": False,
                "operational_only": True,
            }
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "execution.exited_grant_reconciled",
                payload,
                task_id=grant["task_id"],
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.attempt_exit_resolved",
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "outcome": verdict.status,
                    "failure_class": verdict.failure_class,
                    "evidence_digest": verdict.digest,
                    "was_status": verdict.evidence["was_status"],
                    "automatic": True,
                    "is_evidence": False,
                    **{
                        k: payload[k]
                        for k in ("grant_id", "settlement_cents", "released_hold_cents")
                    },
                },
                task_id=grant["task_id"],
            )
            current = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (ctx.campaign["id"],)
            ).fetchone()
            if current["status"] in STUCK_CAMPAIGN:
                record_slot_freed(
                    connection,
                    current,
                    fresh,
                    reason=CONFIRMED_EXIT,
                    trigger="stuck_campaign_reconcile",
                    record_event=self.store.record_runner_event,
                    grant_id=grant["id"],
                )
        self._actions.append(f"exit_resolved:{key}:{attempt['attempt']}:{verdict.failure_class}")
        return True

    # -- exited without a report (ADR 0158) -----------------------------------------

    def _close_unreported_exits(self, ctx: _Ctx) -> None:
        """Close admitted or running attempts whose container the stage watcher saw exit and
        whose executor never reported (``campaign_exit_without_report``)."""
        rows = self._rows(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND status IN "
            "('admitted','running') AND settled_cents IS NULL AND grant_id IS NOT NULL "
            "AND operation_id IS NOT NULL",
            (ctx.campaign["id"],),
        )
        for attempt in rows:
            try:
                self._close_unreported_exit(ctx, attempt)
            except (sqlite3.IntegrityError, Conflict):
                log.error("unreported-exit close rolled back for attempt %s", attempt["id"])
            except (StepFailed, frames.FrameRefused) as error:
                log.warning(
                    "unreported-exit close refused for attempt %s: %s", attempt["id"], error
                )

    def _close_unreported_exit(self, ctx: _Ctx, attempt: dict[str, Any]) -> bool:
        """Close one attempt, settle it at zero and release its grant and slot in one transaction.

        Re-assessed inside the transaction under the runner lease and guarded on the grant's
        revision (``release_grant``), exactly like ``_resolve_exited``: a second closer (ADR 0053,
        ADR 0048, a human reconcile, a second sweep) raises ``Conflict`` and rolls this back."""
        key = attempt["stage_key"]
        try:
            stage = self._spec_stage(ctx, key)
            descriptor = self._provider(stage).descriptor
        except KeyError:
            return False
        free = descriptor.kind == "worker_grant" and not descriptor.billable
        with self.store.runner_connection() as connection:
            fresh = connection.execute(
                "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt["id"],)
            ).fetchone()
            if fresh is None:
                return False
            verdict = assess_unreported_exit(
                connection,
                fresh,
                now=self.now(),
                free_worker_grant=free,
                transient_codes=frozenset(stage.retry.transient_exit_codes),
                grace=self.exit_report_grace_seconds,
                progress=self.upload_progress,
                approval_expires=_approval_expiry(ctx),
            )
            if verdict is None:
                return False
            self._hold_lease(connection)
            status, failure_class, detail = verdict.status, verdict.failure_class, verdict.detail
            if (
                verdict.exit_class in ("killed", "oom")
                and stage.retry.infra_retries > 0
                and verdict.exit_code in stage.retry.infra_exit_codes
            ):
                # ADR 0058: with infrastructure retries on, a kill spends the infra bound, not a
                # scientific retry. Once that bound is spent the close stays failed_transient /
                # exited_without_report (never permanent on the watcher's word) and the stage's
                # own max_attempts ends it.
                infra = self._infra_failure(
                    ctx,
                    key,
                    stage,
                    fresh,
                    verdict.exit_code,
                    "failed_permanent",
                    "undeclared_exit_code",
                    connection,
                )
                if infra is not None:
                    status, failure_class = infra[0], infra[1]
                    detail = f"{infra[2]}; {verdict.detail}"[:500]
            now = _iso(self.now())
            grant = connection.execute(
                "SELECT * FROM execution_grants WHERE id=?", (fresh["grant_id"],)
            ).fetchone()
            actor = self._actor_principal(connection, ctx.campaign["id"])
            if (
                release_grant(connection, grant, cents=verdict.cents, principal_id=actor, now=now)
                is None
            ):
                return False
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND settled_cents IS NULL AND status IN ('admitted','running')",
                (attempt["id"],),
                status=status,
                failure_class=failure_class,
                failure_detail=detail,
            )
            evidence = {"evidence_digest": verdict.digest, **verdict.evidence}
            self._settle(
                connection, attempt["id"], verdict.cents, verdict.basis, {"exit_resolved": evidence}
            )
            payload = {
                "grant_id": grant["id"],
                "operation_id": verdict.evidence["operation_id"],
                "settlement_cents": verdict.cents,
                "released_hold_cents": verdict.evidence["hold_cents"],
                "observation_cursor": None,
                "watch_event_cursor": verdict.evidence["watch_event_cursor"],
                "provider_termination_inferred": False,
                "operational_only": True,
            }
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "execution.exited_grant_reconciled",
                payload,
                task_id=grant["task_id"],
            )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.attempt_exit_resolved",
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "outcome": status,
                    "failure_class": failure_class,
                    "closed_reason": verdict.failure_class,
                    "exit_class": verdict.exit_class,
                    "exit_code": verdict.exit_code,
                    "watch_event_cursor": verdict.evidence["watch_event_cursor"],
                    "evidence_digest": verdict.digest,
                    "was_status": verdict.evidence["was_status"],
                    "automatic": True,
                    "is_evidence": False,
                    **{
                        k: payload[k]
                        for k in ("grant_id", "settlement_cents", "released_hold_cents")
                    },
                },
                task_id=grant["task_id"],
            )
        self._actions.append(
            f"exited_without_report:{key}:{attempt['attempt']}:{verdict.exit_class}"
        )
        return True

    # -- blocked --------------------------------------------------------------------

    def _observe_reconciled_unknown(
        self, ctx: _Ctx, attempt: dict[str, Any], *, blocked: bool
    ) -> None:
        """A person reconciled one unknown attempt's grant through the evidence routes: settle
        it and move its stage on. Runs for a blocked campaign, and (ADR 0234) for a running one
        whose stage is held alone under ``continue``."""
        # Not-started evidence (ADR 0046) already ran this tick (``_reconcile_stuck``).
        grant = self._one("SELECT * FROM execution_grants WHERE id=?", (attempt["grant_id"],))
        if grant is not None and grant["status"] == "reconciled":
            try:
                cents, basis = self._settlement_for(
                    self._spec_stage(ctx, attempt["stage_key"]), attempt
                )
            except _Waiting:
                return  # claimed and no recorded charge yet: wait, never zero
            key = attempt["stage_key"]
            if self._reconciled_retryable(ctx, grant["id"]):
                # ADR 0216: a person reconciled it as retryable infrastructure.
                self._settle_retryable(ctx, key, attempt, cents, basis)
                return
            current = self._spec_stage(ctx, key)
            with self.store.runner_connection() as connection:
                # ADR 0060 addendum: a reconciled attempt that provably never started,
                # settled at zero, moves the stage to its next candidate instead.
                moved = self._class_fallback(
                    ctx,
                    key,
                    current,
                    attempt,
                    "reconciled_unknown",
                    connection,
                    settled=cents,
                )
                if not moved:
                    self._touch(
                        connection,
                        "campaign_stage_attempts",
                        "id=?",
                        (attempt["id"],),
                        status="failed_permanent",
                    )
                self._settle(connection, attempt["id"], cents, basis)
                if moved:
                    self._touch(
                        connection,
                        "campaign_stages",
                        "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                        (ctx.campaign["id"], key),
                        status="preparing",
                    )
                elif blocked:
                    # Only a blocked campaign frees its releases here: a running one has other
                    # stages still reading theirs (ADR 0234).
                    self._free_campaign_releases(
                        connection, ctx.campaign["id"], "attempt_settled_while_blocked"
                    )
            if moved:
                return
            self._set_stage(ctx, attempt["stage_key"], status="failed")
            with self.store.runner_connection() as connection:
                self._record_stage_failure(
                    connection, ctx, attempt["stage_key"], "observed_unknown"
                )

    def _drive_blocked(self, ctx: _Ctx) -> None:
        """A human reconciles an unknown grant through the evidence routes; observe it."""
        if (self._campaign(ctx.campaign["id"])["stop_reason"] or "").startswith("budget_overrun"):
            return  # a late Salad charge overran the cap; only a human cancel proceeds
        rows = self._rows(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND status='unknown'",
            (ctx.campaign["id"],),
        )
        for attempt in rows:
            self._observe_reconciled_unknown(ctx, attempt, blocked=True)
        remaining = self._one(
            "SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND status='unknown'",
            (ctx.campaign["id"],),
        )
        current = self._campaign(ctx.campaign["id"])
        if remaining is not None and (current["stop_reason"] or "").startswith("cancel:"):
            # ADR 0216: a campaign blocked while cancelling hands back to the cancel, which
            # finishes past its unknown attempts at their holds (reduce-only).
            with self.store.runner_connection() as connection:
                moved = connection.execute(
                    "UPDATE campaigns SET status='cancel_requested', updated_at=? "
                    "WHERE id=? AND status='blocked'",
                    (_iso(self.now()), ctx.campaign["id"]),
                ).rowcount
                if moved:
                    self.store.record_runner_event(
                        connection,
                        current,
                        "campaign.unblocked",
                        {"cancelling": True, "past_unknown": True, "at": _iso(self.now())},
                    )
            return
        if remaining is None:
            if self._runner_error_block_stands(ctx.campaign["id"], ctx.campaign["project_id"]):
                return  # the breaker's block: a person re-approves (or cancels) first
            campaign = self._campaign(ctx.campaign["id"])
            stop_reason = campaign["stop_reason"] or ""
            cancelling = stop_reason.startswith("cancel:")
            # The breaker's own stop reason is operational, not a stop decision: a re-approved
            # campaign resumes without it (the reason stays on the runner_error event).
            # A stored-spec block is the same: the spec verifies again, so the reason is gone.
            cleared = stop_reason.startswith(RUNNER_ERROR_PREFIX) or stop_reason in (
                STORED_SPEC_REASONS
            )
            with self.store.runner_connection() as connection:
                connection.execute(
                    "UPDATE campaigns SET status=?, updated_at=?, stop_reason=CASE WHEN ? "
                    "THEN NULL ELSE stop_reason END WHERE id=? AND status='blocked'",
                    (
                        "cancel_requested" if cancelling else "running",
                        _iso(self.now()),
                        cleared,
                        ctx.campaign["id"],
                    ),
                )
                self.store.record_runner_event(
                    connection,
                    campaign,
                    "campaign.unblocked",
                    # ``at`` (the runner's clock) restarts the Salad silent-executor clock.
                    {
                        "cancelling": cancelling,
                        "at": _iso(self.now()),
                        **({"cleared_stop_reason": stop_reason[:300]} if cleared else {}),
                    },
                )

    def _reconciled_retryable(self, ctx: _Ctx, grant_id: str) -> bool:
        """The grant was reconciled through the retryable-infrastructure route (ADR 0216)."""
        return (
            self._one(
                """SELECT 1 FROM events WHERE project_id=? AND event_type=?
                AND json_extract(payload_json,'$.grant_id')=? LIMIT 1""",
                (ctx.campaign["project_id"], RETRYABLE_RECONCILE_EVENT, grant_id),
            )
            is not None
        )

    def _settle_retryable(
        self, ctx: _Ctx, key: str, attempt: dict[str, Any], cents: int, basis: str
    ) -> None:
        """ADR 0216: settle a retryable-reconciled unknown attempt at the grant's settlement and
        retry its stage within ``retry.infra_retries`` (never a scientific retry); with none
        left, only this stage fails, under ``infra_reconciled_retryable``. One transaction for
        the attempt, its settlement, its stage and one event."""
        spec_stage = self._spec_stage(ctx, key)
        others = [a for a in self._attempts(ctx, key) if a["id"] != attempt["id"]]
        used, limit = infra_attempts(others), spec_stage.retry.infra_retries
        released = self._holdout_no_retry(ctx, spec_stage, attempt)
        retry = used < limit and not released
        code = (
            HOLDOUT_RELEASED if released else IN_PLACE_RETRY if retry else INFRA_RETRIES_EXHAUSTED
        )
        failed_as = f"holdout_spent:{INFRA_RECONCILED_RETRYABLE}"
        if not released:
            failed_as = INFRA_RECONCILED_RETRYABLE
        detail = (
            "reconciled by a person as retryable infrastructure at the guardian's bound; "
            + (
                f"infrastructure failure, retry {used + 1} of {limit} allowed"
                if retry
                else "the sealed holdout was released, so no retry"
                if released
                else f"no infrastructure retry left ({used} of {limit})"
            )
        )[:500]
        with self.store.runner_connection() as connection:
            self._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND status='unknown'",
                (attempt["id"],),
                status="failed_transient" if retry else "failed_permanent",
                failure_class=INFRA_RECONCILED_RETRYABLE,
                failure_detail=detail,
            )
            self._settle(connection, attempt["id"], cents, basis)
            if retry:
                self._touch(
                    connection,
                    "campaign_stages",
                    "campaign_id=? AND stage_key=? AND status='blocked_unknown'",
                    (ctx.campaign["id"], key),
                    status="preparing",
                )
            else:
                self._touch(
                    connection,
                    "campaign_stages",
                    "campaign_id=? AND stage_key=?",
                    (ctx.campaign["id"], key),
                    status="failed",
                )
                # ADR 0234: ``stop`` keeps the fail-fast stop reason; ``continue`` fails only
                # this stage (its dependants skip, siblings keep running and their retries).
                self._record_stage_failure(connection, ctx, key, failed_as)
                status = connection.execute(
                    "SELECT status FROM campaigns WHERE id=?", (ctx.campaign["id"],)
                ).fetchone()["status"]
                if not isolation.isolates(ctx.spec, key) or status == "blocked":
                    # Only a blocked (or fail-fast) campaign frees its releases here: a running
                    # one has other stages still reading theirs.
                    self._free_campaign_releases(
                        connection, ctx.campaign["id"], "attempt_settled_while_blocked"
                    )
            self.store.record_runner_event(
                connection,
                ctx.campaign,
                "campaign.attempt_reconciled_retryable",
                {
                    "stage_key": key,
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "grant_id": attempt["grant_id"],
                    "settlement_cents": cents,
                    "settlement_basis": basis,
                    "retried": retry,
                    "infra_retries_used": used + 1 if retry else used,
                    "infra_retries_max": limit,
                    "consumed_scientific_retry": False,
                    **retry_reason(code),
                },
            )
        self._actions.append(f"reconciled_retryable:{key}:{attempt['attempt']}:{retry}")

    # -- completion -----------------------------------------------------------------

    def _maybe_complete(self, ctx: _Ctx) -> None:
        campaign = self._campaign(ctx.campaign["id"])
        if campaign["status"] not in {"running", "stopping"}:
            return
        stages = self._rows(
            "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?", (campaign["id"],)
        )
        if any(stage["status"] not in TERMINAL_STAGE for stage in stages):
            return
        attempts = self._rows(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=?", (campaign["id"],)
        )
        if any(
            attempt["status"] not in TERMINAL_ATTEMPT
            or (attempt["grant_id"] is not None and attempt["settled_cents"] is None)
            for attempt in attempts
        ):
            return
        if self._budget > 0 and self._revoke_releases(ctx):
            return
        if self._rows(
            """SELECT 1 FROM snapshot_releases r WHERE r.status='active' AND EXISTS (SELECT 1
            FROM campaign_stage_attempts a WHERE a.campaign_id=? AND a.release_id=r.id)""",
            (campaign["id"],),
        ):
            return
        reason = campaign["stop_reason"] or ""
        if any(stage["status"] == "failed" for stage in stages):
            final = "failed"
        elif reason.startswith("cancel:"):
            final = "cancelled"
        elif reason:
            final = "stopped"
        elif all(stage["status"] == "succeeded" for stage in stages):
            final = "succeeded"
        elif self._rows(
            "SELECT 1 FROM campaign_stage_cancels WHERE campaign_id=?", (campaign["id"],)
        ) and all(stage["status"] in {"succeeded", "cancelled", "skipped"} for stage in stages):
            final, reason = "stopped", "stage_cancelled"
        else:
            final = "failed"
        if final == "failed" and not reason:
            # ADR 0234: a campaign that continued past a stage failure ends with that first
            # failure as its reason, as the fail-fast stop would have named it.
            reason = self._first_stage_failure(ctx)
        self._finish(campaign, final, reason=reason or None)

    def _first_stage_failure(self, ctx: _Ctx) -> str:
        row = self._one(
            """SELECT json_extract(payload_json,'$.stage_key') AS stage_key,
            json_extract(payload_json,'$.reason') AS reason FROM events
            WHERE project_id=? AND event_type=? AND json_extract(payload_json,'$.campaign_id')=?
            AND EXISTS (SELECT 1 FROM campaign_stages s WHERE s.campaign_id=?
                AND s.stage_key=json_extract(payload_json,'$.stage_key') AND s.status='failed')
            ORDER BY cursor LIMIT 1""",
            (
                ctx.campaign["project_id"],
                isolation.STAGE_FAILED_EVENT,
                ctx.campaign["id"],
                ctx.campaign["id"],
            ),
        )
        if row is None or row["stage_key"] is None:
            return ""
        return f"stage_failed:{row['stage_key']}:{row['reason'] or ''}"[:300]

    def _finish(self, campaign: dict[str, Any], status: str, *, reason: str | None = None) -> None:
        """Terminal status, immutable receipt and completion event in one transaction."""
        with self.store.runner_connection() as connection:
            current = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (campaign["id"],)
            ).fetchone()
            if current is None or current["status"] in {
                "succeeded",
                "stopped",
                "failed",
                "cancelled",
            }:
                return
            stamp = _iso(self.now())
            connection.execute(
                "UPDATE campaigns SET status=?, stop_reason=COALESCE(stop_reason, ?), "
                "updated_at=? WHERE id=?",
                (status, reason, stamp, campaign["id"]),
            )
            self._record_stop_origin(connection, dict(current))
            self._free_campaign_releases(connection, campaign["id"], "campaign_terminal_transition")
            # ADR 0068: a claim the campaign never scored stays claimed, as spent, unless it is
            # proven that nothing was released (voided).
            for claim in holdout.spend_open_claims(connection, campaign["id"], stamp):
                self._holdout_event(connection, dict(current), claim)
            receipt, digest = build_receipt(connection, current, status)
            receipt_json = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
            revised = connection.execute(
                "SELECT 1 FROM campaign_receipts WHERE campaign_id=?", (campaign["id"],)
            ).fetchone()
            if revised is None:
                connection.execute(
                    "INSERT INTO campaign_receipts (campaign_id, receipt_json, receipt_digest, "
                    "created_at) VALUES (?,?,?,?)",
                    (campaign["id"], receipt_json, digest, stamp),
                )
            else:
                # ADR 0253: an owner re-measure reopened a campaign that already had its
                # original receipt; the new terminal outcome is an append-only revision.
                approval = connection.execute(
                    """SELECT approving_principal_id FROM campaign_approvals
                    WHERE campaign_id=? ORDER BY (status='active') DESC, approved_at DESC,
                    id DESC LIMIT 1""",
                    (campaign["id"],),
                ).fetchone()
                append_receipt_revision(
                    connection,
                    campaign["id"],
                    receipt_json,
                    digest,
                    reason=f"campaign {status} after re-measure",
                    created_at=stamp,
                    created_by_principal_id=(
                        approval["approving_principal_id"]
                        if approval is not None
                        else current["submitted_by_principal_id"]
                    ),
                )
            self.store.record_runner_event(
                connection,
                dict(current),
                "campaign.completed",
                {"status": status, "receipt_digest": digest},
            )
            self._record_run_attempts(connection, dict(current), stamp)
        self._actions.append(f"completed:{campaign['id']}:{status}")

    def _record_run_attempts(
        self, connection: sqlite3.Connection, campaign: dict[str, Any], stamp: str
    ) -> None:
        """Platform patch 3: count the run on the attempt ledger once its receipt verifies.

        Runs in a savepoint inside the completion transaction. A ledger refusal (no verified
        receipt, a broken hash chain) rolls back only the ledger writes and is recorded as a
        ``campaign.attempt_ledger_refused`` event, so the terminal status and receipt stand.
        That event keeps the ``attempt_ledger_refused`` health alert raised until the owner
        repairs or acknowledges it (``attempt_ledger_alerts``).
        """
        from .attempt_ledger import record_campaign_run_attempts
        from .attempt_ledger_alerts import REFUSED_EVENT

        connection.execute("SAVEPOINT run_attempts")
        try:
            record_campaign_run_attempts(connection, campaign["id"], now=stamp)
        except Exception as error:  # noqa: BLE001 - completion must not be wedged by the ledger
            connection.execute("ROLLBACK TO run_attempts")
            connection.execute("RELEASE run_attempts")
            self.store.record_runner_event(
                connection,
                campaign,
                REFUSED_EVENT,
                {"code": getattr(error, "code", type(error).__name__)},
            )
            return
        connection.execute("RELEASE run_attempts")


# ``step_refused`` is only in old records; an intent that still carries it is named again.
_FAILURE_CLASSES = (frozenset(FAILURE_CLASSES) | {"deadline_too_short"}) - {"step_refused"}


class RunnerHandle:
    def __init__(self, thread: threading.Thread, stop: threading.Event) -> None:
        self._thread = thread
        self._stop = stop

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._thread.join(timeout)


MAX_BACKOFF_SECONDS = 60.0


def backoff_seconds(interval_seconds: float, failures: int) -> float:
    """The wait after ``failures`` consecutive failed ticks: doubling, bounded."""
    if failures <= 0:
        return interval_seconds
    return min(max(interval_seconds, 1.0) * 2 ** min(failures, 16), MAX_BACKOFF_SECONDS)


def start_background(
    state_dir: Path,
    interval_seconds: float,
    *,
    scheduler: bool = True,
    unclaimed_autoreconcile_limit: int = DEFAULT_UNCLAIMED_AUTORECONCILE_LIMIT,
    on_tick: Callable[[], None] | None = None,
) -> RunnerHandle:
    runner = CampaignRunner(
        state_dir,
        scheduler=scheduler,
        unclaimed_autoreconcile_limit=unclaimed_autoreconcile_limit,
    )
    stop = threading.Event()

    def loop() -> None:
        failures = 0
        while not stop.is_set():
            try:
                runner.tick()
                failures = 0
                if on_tick is not None:
                    on_tick()
            except Exception as error:  # noqa: BLE001 - keep the loop alive, log no payloads
                failures += 1
                log.error(
                    "campaign runner tick failed (%d in a row): %s",
                    failures,
                    loop_error_label(error),
                )
            stop.wait(backoff_seconds(interval_seconds, failures))

    thread = threading.Thread(target=loop, name="campaign-runner", daemon=True)
    thread.start()
    return RunnerHandle(thread, stop)


__all__ = ["CampaignRunner", "RunnerHandle", "TickReport", "start_background"]
