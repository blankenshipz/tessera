"""Salad worker-audience commands of the campaign store (ADR 0038 amendment).

These commands are the executor's only write path for a Salad attempt. They are never
exposed over HTTP and are mixed into ``CampaignStore`` so the core store module carries no
vendor-specific code.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from .campaign_infra_retry import STOP_CAUSE_PATTERN
from .campaign_salad_lease_lapse import (
    EXECUTOR_DEFERRED_PREFIX,
    LEASE_WINDOW_SHORT_DEFERRAL,
    QUEUE_WAIT_DEFERRALS,
)
from .campaign_stage_failure_stop import HELD_CAMPAIGN_STATUS, attempt_held
from .salad_no_manifest import NO_MANIFEST_EVENT_FIELD, outcome_reason
from .store import Conflict, NotFound, StoreError, _connect, canonical_digest, utc_now


def _invalid(error: ValidationError) -> StoreError:
    first = error.errors()[0] if error.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", ()))[:200]
    return StoreError(f"Invalid campaign request: {location}: {str(first.get('msg', ''))[:200]}")


# -- Salad worker-audience commands (ADR 0038 amendment; never exposed over HTTP) ---------

SALAD_ACTIVE_PHASES = (
    "leased",
    "awaiting_review",
    "reviewed",
    "capability_ready",
    "route_proposed",
    "route_started",
    "executing",
    "outcome_recorded",
    "awaiting_charge",
    "unknown",
)
_WORKER_CAMPAIGN_STATUSES = ("running", "stopping", "cancel_requested")
# Evidence of spend already made (an outcome, a no-receipt marker, custody evidence) is also
# recorded while the campaign is blocked or paused: a block stops new spend, never the record
# of a run that already happened. Forward commands (package, executing) keep the set above
# (ADR 0038 amendment, v0.104.0).
_EVIDENCE_CAMPAIGN_STATUSES = (*_WORKER_CAMPAIGN_STATUSES, "blocked", "paused_delegation_lapsed")
# The runner's detail for an attempt it called silent: late-importable (``late_importable``).
SILENT_EXECUTOR = "executor silent past the route window"
# The provider confirmed the stop, but the worker's exit report never reached control (a lock, a
# lost connection). The outcome is recorded; only that report is missing, so the attempt stays
# listed to its executor, which reports the exit again, and the runner re-reads it every pass.
EXIT_UNOBSERVED = "no confirmed exited worker observation"
MAX_LIVE_RECEIPT_BYTES = 65536
_Hex32 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_Hex64 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Ident = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class _SaladPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation_id: _Hex32
    lease_id: _Ident
    epoch: Annotated[int, Field(ge=1, le=2**31 - 1)]
    package_digest: _Hex64


_CentsText = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,12}(\.[0-9]{1,12})?$")]


class _AllocationTimeout(BaseModel):
    """The guardian cancelled the group because no instance was ever allocated in time."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    elapsed_seconds: Annotated[int, Field(ge=0, le=86400)]
    deadline_seconds: Annotated[int, Field(ge=1, le=86400)]


class _RouteDeadline(BaseModel):
    """The route deadline cut a run after an instance was seen (elapsed running seconds)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    running_seconds: Annotated[int, Field(ge=0, le=86400)]
    # Which limit stopped the run: the declared-run cap or the route window itself.
    limit: Literal["running_cap", "route_deadline"]
    # Present (False) only when the guardian's adapter said no custody work began.
    custody_work_begun: Literal[False] | None = None


class _StartSilent(BaseModel):
    """ADR 0299: the guardian stopped an assigned container that never made a custody call."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    elapsed_seconds: Annotated[int, Field(ge=0, le=86400)]
    deadline_seconds: Annotated[int, Field(ge=1, le=86400)]
    instance_seen: bool
    first_running: bool


class _PrestartRebind(BaseModel):
    """One re-bind of the guardian to a new allocation before anything ran (bounded text)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    at: Annotated[str, StringConstraints(max_length=40)]
    from_allocation: Annotated[str, StringConstraints(max_length=96)]
    to_allocation: Annotated[str, StringConstraints(max_length=96)]
    reason: Literal["prestart_reallocation"]


class _PrestartRebinds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    count: Annotated[int, Field(ge=1, le=10)]
    events: Annotated[list[_PrestartRebind], Field(max_length=3)]


class _StartFailure(BaseModel):
    """The guardian stopped the group: several distinct machines failed before any custody."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    machines: Annotated[int, Field(ge=0, le=100)]


class _StartEvents(BaseModel):
    """The one system-events read of a failed start: closed tokens only, never text or ids."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    outcome: Literal["read", "empty", "log_quota_exhausted", "unavailable"]
    events: Annotated[
        list[
            Literal[
                "instance_allocated",
                "image_pull",
                "instance_created",
                "instance_started",
                "instance_exited",
                "other",
            ]
        ],
        Field(max_length=6),
    ]
    exit_codes: Annotated[list[Annotated[int, Field(ge=0, le=255)]], Field(max_length=8)]
    machines: Annotated[int, Field(ge=0, le=100)]


class _OutputStall(BaseModel):
    """ADR 0328: the guardian's own count of this frame's authenticated output-plan and
    output-chunk calls it answered late on its own clock (``late``), of those the replies it
    could not finish writing (``cut_off``), the output calls it refused for their content
    (``content_refused``), and whole seconds from the last late or cut-off answer to its first
    recorded stop (``lead_seconds``, absent when no stop followed it)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    late: Annotated[int, Field(ge=0, le=1_000_000)]
    cut_off: Annotated[int, Field(ge=0, le=1_000_000)]
    content_refused: Annotated[int, Field(ge=0, le=1_000_000)]
    lead_seconds: Annotated[int, Field(ge=0, le=1_000_000)] | None = None


class _WorkloadConnections(BaseModel):
    """ADR 0315 (B4): the guardian's own count of this frame's workload connections: calls
    authenticated and bound to the frame, replies fully written, replies cut off mid-write,
    and (only while the guardian process that bound it still runs) the guardian-wide
    connections dropped at the header alarm since the frame was first bound."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    bound: Annotated[int, Field(ge=0, le=1_000_000)]
    served: Annotated[int, Field(ge=0, le=1_000_000)]
    cut_off: Annotated[int, Field(ge=0, le=1_000_000)]
    # Of the cut-off replies, those to input calls only (absent from an older guardian).
    input_cut_off: Annotated[int, Field(ge=0, le=1_000_000)] | None = None
    header_drops_since_bind: Annotated[int, Field(ge=0, le=1_000_000_000)] | None = None
    # B5: whole seconds from the instance first seen running to the first authenticated call.
    first_bound_after_running_seconds: Annotated[int, Field(ge=0, le=1_000_000)] | None = None


class _InputPull(BaseModel):
    """ADR 0315: input ranges the guardian served against a complete pull's plan."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    served: Annotated[int, Field(ge=0, le=1_000_000)]
    planned: Annotated[int, Field(ge=1, le=1_000_000)]


class _GuardianFinal(BaseModel):
    """The final guardian status projection the executor records (nothing else)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    status: Literal["reserved", "armed", "stopped", "reconciled", "unknown"]
    reason: Annotated[str, StringConstraints(max_length=80)]
    orphan: bool
    allocation_uncertain: bool
    escalation_pending: bool
    budget_fenced: bool
    rate_unknown: bool
    published_hourly_rate_usd: _CentsText | None = None
    estimated_exposure_cents: _CentsText | None = None
    actual_billed_cost_cents: Annotated[int, Field(ge=0)] | None = None
    observed_at: Annotated[str, StringConstraints(max_length=40)]
    # Present only for a group cancelled at its allocation deadline (stop cause
    # ``allocation_timeout``), so the stored shape of every other run is unchanged.
    allocation_timeout: _AllocationTimeout | None = None
    # Present only for a deadline stop after an instance was seen (and which limit fired).
    route_deadline: _RouteDeadline | None = None
    # Present only for a group stopped at its first-call deadline (stop cause ``start_silent``).
    start_silent: _StartSilent | None = None
    # Present only when the guardian re-bound its allocation before anything ran.
    prestart_rebinds: _PrestartRebinds | None = None
    # Present only for a group stopped as a suspected start-failure loop / after an events read.
    start_failure: _StartFailure | None = None
    start_events: _StartEvents | None = None
    # Present (True) only for a run whose first stop decision was retaining its output, then
    # closed by the provider-confirmed reconcile after an allocation change while stopping.
    retained_before_move: Literal[True] | None = None
    # Present only when the guardian's first recorded stop cause is one the Salad safety plane
    # made for its own health (``campaign_infra_retry.SAFETY_STOP_CAUSES``, the same closed set).
    safety_stop_cause: (
        Literal[
            "heartbeat_silence",
            "control_disconnect",
            "missed_poll",
            "clock_uncertain",
            "guardian_restart",
            "loop_frame_failed",
            "rate_unknown",
            "provider_unknown",
            "provider_unavailable",
            "accounting_unavailable",
        ]
        | None
    ) = None
    # Present (True) only when the guardian says the frame closed without a machine ever placed,
    # seen running or served by custody (ADR 0225).
    never_allocated: Literal[True] | None = None
    # Present only after a non-zero container exit: the one bounded, sanitized, untrusted-marked
    # container-log tail (``salad_container_log``), re-checked here.
    container_log: dict | None = None
    # Present only when the guardian refused at least one bound-workload call because its own
    # fresh provider read failed or timed out (``workload_read_failures``).
    workload_read_failures: Annotated[int, Field(strict=True, ge=1, le=1_000_000)] | None = None
    # Present (True) only when the last bound-workload call the guardian refused was such an
    # input read failure (a later refusal for any other reason clears it).
    last_refusal_read_failure: Literal[True] | None = None
    # ADR 0315 amendment: present only when the guardian refused at least one authenticated input
    # call only because the platform's own controller heartbeat was stale (answered 503).
    input_heartbeat_refusals: Annotated[int, Field(strict=True, ge=1, le=1_000_000)] | None = None
    # ADR 0293: present only when the guardian recorded that it answered at least one
    # authenticated bound-workload call of this frame late (``workload_late``).
    workload_late: Annotated[int, Field(strict=True, ge=1, le=1_000_000)] | None = None
    # ADR 0293: present only with ``workload_late`` while the latest late custody call is still
    # the frame's last authenticated call: whole seconds from it to the guardian's first
    # recorded stop of the frame (non-zero exit seen, or stop requested).
    workload_late_lead_seconds: Annotated[int, Field(strict=True, ge=0, le=1_000_000)] | None = None
    # ADR 0315: present (True) only when the guardian's last refusal of a workload call was
    # ``provider_unknown`` and it recorded a failed provider read of its own.
    last_refusal_provider_unknown: Literal[True] | None = None
    # ADR 0315: present only when the guardian verified the input manifest: input ranges it
    # served and the ranges a complete pull plans (``{"served", "planned"}``).
    input_pull: _InputPull | None = None
    # ADR 0317: present only when bytes control returned for the input failed the guardian's own
    # verification (manifest or chunk): a bad input, never a retryable custody failure.
    input_verification_failed: Literal[True] | None = None
    # ADR 0315 (B4): present only when the guardian counted at least one bound call or
    # header-alarm drop for the frame (``_WorkloadConnections``).
    workload_connections: _WorkloadConnections | None = None
    # ADR 0328: present only when the guardian recorded a late or cut-off answer to one of the
    # frame's output calls (``_OutputStall``).
    output_stall: _OutputStall | None = None
    # ADR 0328: present only with ``workload_read_failures`` while no content refusal followed
    # the last counted read failure: whole seconds from it to the guardian's first recorded stop.
    read_failure_lead_seconds: Annotated[int, Field(strict=True, ge=0, le=1_000_000)] | None = None
    # ADR 0315: present only when the workload's own failure report carried an exit code.
    workload_exit_code: Annotated[int, Field(strict=True, ge=-1_000_000, le=1_000_000)] | None = (
        None
    )
    # Present only when the guardian recorded a first stop cause for the frame: the cause of its
    # first stop decision (``status()['stop_cause']``), kept as one closed token. A live receipt
    # keeps only the last cause its run read, which may be from before the stop.
    stop_cause: Annotated[str, StringConstraints(pattern=STOP_CAUSE_PATTERN)] | None = None

    @field_validator("container_log")
    @classmethod
    def _closed_container_log(cls, value):
        from .salad_container_log import closed_container_log

        if value is not None and closed_container_log(value) is None:
            raise ValueError("container_log is not the closed shape")
        return value


def _final_dump(final: _GuardianFinal) -> dict:
    """The final as stored: an unset ``route_deadline.custody_work_begun`` is left out, so a
    route-deadline record without it keeps its earlier stored shape (and digest)."""
    dumped = final.model_dump()
    connections = dumped.get("workload_connections")
    if type(connections) is dict:
        for key in (
            "input_cut_off",
            "header_drops_since_bind",
            "first_bound_after_running_seconds",
        ):
            if connections.get(key) is None:
                connections.pop(key, None)
    stall = dumped.get("output_stall")
    if type(stall) is dict and stall.get("lead_seconds") is None:
        stall.pop("lead_seconds", None)
    cut = dumped.get("route_deadline")
    if type(cut) is dict and cut.get("custody_work_begun") is None:
        cut.pop("custody_work_begun", None)
    return dumped


def _stored_final(final: _GuardianFinal) -> str:
    """The guardian final as the control plane stores it (``guardian_final_json``)."""
    return json.dumps(
        {
            key: value
            for key, value in _final_dump(final).items()
            # Absent unless used, so the stored shape (and its digest) of every run without one
            # of these additive records is unchanged.
            if key
            not in (
                "allocation_timeout",
                "prestart_rebinds",
                "route_deadline",
                "start_silent",
                "start_failure",
                "start_events",
                "safety_stop_cause",
                "retained_before_move",
                "never_allocated",
                "container_log",
                "workload_read_failures",
                "last_refusal_read_failure",
                "input_heartbeat_refusals",
                "workload_late",
                "workload_late_lead_seconds",
                "stop_cause",
                "last_refusal_provider_unknown",
                "input_pull",
                "input_verification_failed",
                "workload_exit_code",
                "workload_connections",
                "output_stall",
                "read_failure_lead_seconds",
            )
            or value is not None
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _partial_without_custody_evidence(connection, row, manifest_id, receipt) -> bool:
    """True when the manifest lists fewer files than the approved plan declares and the live
    receipt does not carry the guardian's interruption evidence (allocation change, custody work
    begun, provider stop confirmed)."""
    from .artifact_manifests import grant_manifest_is_partial

    manifest = connection.execute(
        """SELECT artifacts_json, grant_id FROM artifact_manifests WHERE id=? AND lease_id=?
        AND operation_id=?""",
        (manifest_id, row["lease_id"], row["operation_id"]),
    ).fetchone()
    if manifest is None:
        return False  # an unknown manifest is refused where it is read, as before
    grant = connection.execute(
        "SELECT * FROM execution_grants WHERE id=?", (manifest["grant_id"],)
    ).fetchone()
    if grant is not None and not grant_manifest_is_partial(
        connection, grant, manifest["artifacts_json"]
    ):
        return False
    return not (
        receipt.get("guardian_stop_cause") == "allocation_changed"
        and receipt.get("custody_work_begun") is True
        and receipt.get("provider_stop_confirmed") is True
    )


class _SaladOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    route_id: _Ident
    live_receipt: dict[str, Any]
    manifest_id: _Ident | None = None
    provider_id: _Ident | None = None
    estimated_exposure: dict[str, Any] | None = None
    guardian_final: _GuardianFinal | None = None


LIVE_CHECK_NO_RECEIPT = "live_check_no_receipt"
# ADR 0212 addendum: the executor's word that the route's live check is gone (a crash, an
# out-of-memory kill, a reboot or a timeout of the executor) with no receipt on its disk, carrying
# the guardian's terminal final for the route as the executor read it (read-only status).
ROUTE_LOST_EVENT = "campaign.salad_route_lost_no_receipt"
_TERMINAL_GUARDIAN = frozenset({"stopped", "reconciled"})


def _stored_terminal_final(row: Any) -> str | None:
    """The attempt's stored guardian final when it is terminal, else None (or unreadable)."""
    try:
        stored = json.loads(row["guardian_final_json"] or "null")
    except ValueError:
        return None
    if type(stored) is not dict or stored.get("status") not in _TERMINAL_GUARDIAN:
        return None
    return row["guardian_final_json"]


# The executor's typed refusal of an attempt it was handed but will not run (ADR 0212 addendum):
# the waiting reason is ``EXECUTOR_REFUSED_PREFIX + code`` and the runner unwinds it at once.
EXECUTOR_REFUSED_PREFIX = "executor_refused:"
EXECUTOR_REFUSAL_CODES = frozenset(
    {"different_profile", "plan_budget_above_profile", "step_breaker_open"}
)
EXECUTOR_REFUSED_EVENT = "campaign.salad_executor_refused"
_DEFERRAL_PATTERN = r"^[a-z_]{1,40}$"
_DetailKey = Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,32}$")]
_DetailValue = int | Annotated[str, StringConstraints(max_length=40)]
# Phases before any route is started: nothing can have been sent to the provider.
_REFUSABLE_PHASES = (
    "awaiting_lease",
    "leased",
    "awaiting_review",
    "reviewed",
    "capability_ready",
    "route_proposed",
)


# ADR 0241: the executor's report that it deferred an attempt's route (a closed short token);
# the waiting reason becomes ``EXECUTOR_DEFERRED_PREFIX + reason``.
DEFERRED_EVENT = "campaign.salad_route_deferred"
_DEFERRABLE_PHASES = (*_REFUSABLE_PHASES, "route_started")


class _SaladDeferral(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    reason: Annotated[str, StringConstraints(max_length=40, pattern=_DEFERRAL_PATTERN)]
    detail: Annotated[dict[_DetailKey, _DetailValue], Field(max_length=6)] | None = None


class _SaladRouteLost(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    route_id: _Ident
    guardian_final: _GuardianFinal


class _SaladRefusal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    code: Annotated[str, StringConstraints(min_length=1, max_length=60)]
    step: Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,20}$")] | None = None


class _SaladCustodyEvidence(BaseModel):
    """The guardian's own custody status for the route, as the trusted executor read it over the
    authenticated admin channel (never the workload's word)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    route_id: _Ident
    custody_work_begun: bool
    stop_cause: str | None = Field(default=None, max_length=60)


class _SaladNoReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    route_id: _Ident


def _salad_attempt(
    connection: sqlite3.Connection,
    worker: Mapping[str, Any],
    attempt_id: str,
    statuses: tuple[str, ...] = _WORKER_CAMPAIGN_STATUSES,
) -> sqlite3.Row:
    """The Salad attempt row for this worker, tenant-checked; refuses a campaign whose status
    is not in ``statuses`` (forward commands: running/stopping/cancel_requested)."""
    row = connection.execute(
        """SELECT sa.*, a.campaign_id, a.stage_key, a.grant_id, c.status AS campaign_status,
        c.project_id AS campaign_project_id, g.worker_principal_id AS grant_worker,
        a.status AS attempt_status, a.attempt AS attempt_number,
        a.settled_cents AS attempt_settled_cents,
        g.status AS grant_status
        FROM campaign_salad_attempts sa
        JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
        JOIN campaigns c ON c.id = a.campaign_id
        LEFT JOIN execution_grants g ON g.id = a.grant_id
        WHERE sa.attempt_id = ? AND c.org_id = ?""",
        (attempt_id, worker["org_id"]),
    ).fetchone()
    if row is None or row["grant_worker"] != worker["id"]:
        raise NotFound("Salad campaign attempt was not found.")
    if row["campaign_status"] not in statuses:
        raise Conflict("The campaign is not running; no Salad progress is recorded.")
    return row


def late_importable(row: Mapping[str, Any]) -> bool:
    """The sanctioned late import (v0.104.0): an attempt the runner called ``unknown`` only
    because the executor was silent past the route window, or only because no worker exit was
    reported, still unsettled, its grant unresolved. A silent one's outcome may still be recorded;
    one that only lacks the exit keeps its recorded outcome and gets the exit alone. The runner
    then re-runs the unchanged ``verify_outcome``. A reconciled grant or a settled attempt is
    never late-imported."""
    return (
        row["phase"] == "unknown"
        and row["waiting_reason"] in (SILENT_EXECUTOR, EXIT_UNOBSERVED)
        and row["attempt_status"] == "unknown"
        and row["attempt_settled_cents"] is None
        and row["grant_status"] in ("active", "cancel_requested")
    )


CUSTODY_EVIDENCE_EVENT = "campaign.salad_custody_observed"


def _salad_move(
    store: Any,
    connection: sqlite3.Connection,
    worker: Mapping[str, Any],
    row: sqlite3.Row,
    fields: Mapping[str, Any],
    event: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    now = utc_now()
    names = list(fields)
    assignments = ", ".join(f"{name}=?" for name in names)
    updated = connection.execute(
        f"UPDATE campaign_salad_attempts SET {assignments}, revision=revision+1, updated_at=? "
        "WHERE attempt_id=? AND revision=?",
        (*[fields[name] for name in names], now, row["attempt_id"], row["revision"]),
    ).rowcount
    if updated != 1:
        raise Conflict("Salad attempt changed concurrently.")
    store._event(
        connection,
        worker,
        row["campaign_project_id"],
        None,
        event,
        row["revision"] + 1,
        {"campaign_id": row["campaign_id"], "attempt_id": row["attempt_id"], **payload},
    )
    return {"attempt_id": row["attempt_id"], **fields, "revision": row["revision"] + 1}


class SaladWorkerCommands:
    """Mixin: the Salad executor's package, executing and outcome commands."""

    def record_salad_package(self, worker, attempt_id, key, payload):
        try:
            body = _SaladPackage.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        digest = canonical_digest(dict(payload))

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id)
            if row["phase"] != "awaiting_lease":
                raise Conflict("Salad attempt is not awaiting a lease.")
            operation = connection.execute(
                "SELECT * FROM external_operations WHERE operation_id=? AND org_id=?",
                (body.operation_id, live["org_id"]),
            ).fetchone()
            if (
                operation is None
                or operation["grant_id"] != row["grant_id"]
                or operation["worker_principal_id"] != live["id"]
                or operation["lease_id"] != body.lease_id
                or operation["epoch"] != body.epoch
                or operation["package_digest"] != body.package_digest
                or operation["adapter_version"] != "kubernetes-job-v1"
            ):
                raise Conflict("Operation does not match the attempt's grant, lease and package.")
            # The wait for a lease is over: a deferral reported during it says nothing about a
            # later lapse, so it must not be read as the reason of one.
            waited = str(row["waiting_reason"] or "").startswith(EXECUTOR_DEFERRED_PREFIX)
            moved = _salad_move(
                self,
                connection,
                live,
                row,
                {
                    "phase": "leased",
                    **({"waiting_reason": None} if waited else {}),
                    "operation_id": body.operation_id,
                    "lease_id": body.lease_id,
                    "epoch": body.epoch,
                    "package_digest": body.package_digest,
                },
                "campaign.salad_package_recorded",
                {"operation_id": body.operation_id, "package_digest": body.package_digest},
            )
            return 200, moved

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/package",
            digest,
            command,
            audience="worker",
        )

    def mark_salad_executing(self, worker, attempt_id, key):
        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id)
            if row["phase"] != "route_started":
                raise Conflict("Salad attempt has no started route to execute.")
            return 200, _salad_move(
                self,
                connection,
                live,
                row,
                {"phase": "executing"},
                "campaign.salad_executing",
                {"route_id": row["route_id"]},
            )

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/executing",
            canonical_digest({"attempt_id": attempt_id}),
            command,
            audience="worker",
        )

    def record_salad_custody_evidence(self, worker, attempt_id, key, payload):
        """Record, before any partial manifest is uploaded, whether the guardian says custody
        work had begun for the attempt's operation. Control's admission of a manifest that lacks
        declared files reads this record and fails closed without it."""
        try:
            body = _SaladCustodyEvidence.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            if row["phase"] not in ("executing", "route_started"):
                raise Conflict("Salad attempt has no running route.")
            if row["route_id"] != body.route_id:
                raise Conflict("Evidence names a route this attempt did not start.")
            self._event(
                connection,
                live,
                row["campaign_project_id"],
                None,
                CUSTODY_EVIDENCE_EVENT,
                row["revision"],
                {
                    "campaign_id": row["campaign_id"],
                    "attempt_id": row["attempt_id"],
                    "route_id": body.route_id,
                    "operation_id": row["operation_id"],
                    "custody_work_begun": body.custody_work_begun,
                    "stop_cause": body.stop_cause,
                },
            )
            return 200, {"attempt_id": row["attempt_id"], "recorded": True}

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/custody-evidence",
            canonical_digest(dict(payload)),
            command,
            audience="worker",
        )

    def record_salad_no_receipt(self, worker, attempt_id, key, payload):
        """The live check exited on its own without a receipt; the route stays ``executing``.

        Only a marker: the executor asserts nothing about effects. The runner decides from
        control's own records (no create/start claim, no route effect) whether the attempt
        ends as unclaimed; any claim or effect keeps today's wait-then-unknown path."""
        try:
            body = _SaladNoReceipt.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            if row["phase"] != "executing":
                raise Conflict("Salad attempt has no executing route.")
            if row["route_id"] != body.route_id:
                raise Conflict("Report names a route this attempt did not start.")
            return 200, _salad_move(
                self,
                connection,
                live,
                row,
                {"waiting_reason": LIVE_CHECK_NO_RECEIPT},
                "campaign.salad_no_receipt",
                {"route_id": body.route_id, "reason": LIVE_CHECK_NO_RECEIPT},
            )

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/no-receipt",
            canonical_digest(dict(payload)),
            command,
            audience="worker",
        )

    def record_salad_route_lost(self, worker, attempt_id, key, payload):
        """ADR 0212 addendum: the executor resumed an attempt whose live check is gone with no
        receipt on its disk, and the guardian's read-only status for the route is terminal.

        Records that guardian final (``guardian_final_json``) and one ``ROUTE_LOST_EVENT``; the
        runner alone decides from control's own records whether the attempt resolves as
        retryable infrastructure. Accepted only for an ``executing`` attempt with no recorded
        outcome, or the sanctioned late-importable ``unknown`` (``late_importable``). A stored
        terminal final is never overwritten. Nothing about effects or spend is asserted."""
        try:
            body = _SaladRouteLost.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        if body.guardian_final.status not in _TERMINAL_GUARDIAN:
            raise Conflict("The guardian has not stopped the route.")

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            if row["phase"] != "executing" and not late_importable(row):
                raise Conflict("Salad attempt has no executing route.")
            if row["route_id"] != body.route_id:
                raise Conflict("Report names a route this attempt did not start.")
            if row["live_receipt_json"] is not None:
                raise Conflict("Salad attempt already has a recorded outcome.")
            fields: dict[str, Any] = {}
            if _stored_terminal_final(row) is None:
                fields["guardian_final_json"] = _stored_final(body.guardian_final)
            else:
                # Already terminal: keep it; only the executor's no-receipt word is recorded.
                fields["waiting_reason"] = row["waiting_reason"]
            return 200, _salad_move(
                self,
                connection,
                live,
                row,
                fields,
                ROUTE_LOST_EVENT,
                {
                    "route_id": body.route_id,
                    "guardian_status": body.guardian_final.status,
                    "guardian_reason": body.guardian_final.reason[:80],
                },
            )

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/route-lost",
            canonical_digest(dict(payload)),
            command,
            audience="worker",
        )

    def record_salad_refusal(self, worker, attempt_id, key, payload):
        """ADR 0212 addendum: the executor will not run this attempt (a closed code: its stage
        names a profile it does not serve, its plan budget is above the profile's cap, or its
        per-attempt step breaker opened). Only before any route is started, so nothing was
        sent; the waiting reason becomes ``EXECUTOR_REFUSED_PREFIX + code`` and the runner
        unwinds the attempt at once on control's own no-claim proof, never by waiting out the
        grant."""
        try:
            body = _SaladRefusal.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        if body.code not in EXECUTOR_REFUSAL_CODES:
            raise StoreError("Unknown executor refusal code.")

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            if row["phase"] not in _REFUSABLE_PHASES or row["attempt_status"] not in (
                "admitted",
                "running",
            ):
                raise Conflict("Salad attempt is past the point an executor may refuse it.")
            reason = EXECUTOR_REFUSED_PREFIX + body.code
            if row["waiting_reason"] == reason:
                return 200, {"attempt_id": row["attempt_id"], "waiting_reason": reason}
            return 200, _salad_move(
                self,
                connection,
                live,
                row,
                {"waiting_reason": reason},
                EXECUTOR_REFUSED_EVENT,
                {"code": body.code, "step": body.step, "phase": row["phase"]},
            )

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/refusal",
            canonical_digest(dict(payload)),
            command,
            audience="worker",
        )

    def record_salad_deferral(self, worker, attempt_id, key, payload):
        """ADR 0241: the executor deferred this attempt's route (no free slot, a short lease
        window, a full guardian). Only the attempt's own worker, and only before the route runs
        (``awaiting_lease`` through ``route_started``). The waiting reason becomes
        ``EXECUTOR_DEFERRED_PREFIX + reason`` when it changes, never over an executor refusal;
        one event per (attempt, reason). Nothing is unwound: a requeue only quotes the reason.

        ``lease_window_short`` never replaces a queue wait (``QUEUE_WAIT_DEFERRALS``): the
        executor checks the lease first, so a wait that outlasted the lease reports the short
        window last and never repeats why it waited. Its event is still recorded."""
        try:
            body = _SaladDeferral.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            if row["phase"] not in _DEFERRABLE_PHASES or row["attempt_status"] not in (
                "admitted",
                "running",
            ):
                raise Conflict("Salad attempt is past the point an executor may defer it.")
            reason = EXECUTOR_DEFERRED_PREFIX + body.reason
            current = row["waiting_reason"]
            if current == reason or str(current or "").startswith(EXECUTOR_REFUSED_PREFIX):
                return 200, {"attempt_id": row["attempt_id"], "waiting_reason": current}
            seen = connection.execute(
                """SELECT 1 FROM events WHERE project_id=? AND event_type=?
                AND json_extract(payload_json, '$.attempt_id') = ?
                AND json_extract(payload_json, '$.reason') = ? LIMIT 1""",
                (row["campaign_project_id"], DEFERRED_EVENT, row["attempt_id"], body.reason),
            ).fetchone()
            if (
                body.reason == LEASE_WINDOW_SHORT_DEFERRAL
                and str(current or "").removeprefix(EXECUTOR_DEFERRED_PREFIX)
                in QUEUE_WAIT_DEFERRALS
            ):
                if seen is not None:
                    return 200, {"attempt_id": row["attempt_id"], "waiting_reason": current}
                reason = current
            if seen is None:
                return 200, _salad_move(
                    self,
                    connection,
                    live,
                    row,
                    {"waiting_reason": reason},
                    DEFERRED_EVENT,
                    {
                        "stage_key": row["stage_key"],
                        "attempt": row["attempt_number"],
                        "phase": row["phase"],
                        "reason": body.reason,
                        "detail": dict(body.detail or {}),
                    },
                )
            updated = connection.execute(
                "UPDATE campaign_salad_attempts SET waiting_reason=?, revision=revision+1, "
                "updated_at=? WHERE attempt_id=? AND revision=?",
                (reason, utc_now(), row["attempt_id"], row["revision"]),
            ).rowcount
            if updated != 1:
                raise Conflict("Salad attempt changed concurrently.")
            return 200, {"attempt_id": row["attempt_id"], "waiting_reason": reason}

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/deferral",
            canonical_digest(dict(payload)),
            command,
            audience="worker",
        )

    def record_salad_outcome(self, worker, attempt_id, key, payload):
        try:
            body = _SaladOutcome.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        encoded = json.dumps(body.live_receipt, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode()) > MAX_LIVE_RECEIPT_BYTES:
            raise StoreError("Live receipt is too large.")
        digest = canonical_digest(dict(payload))

        def command(connection, live):
            row = _salad_attempt(connection, live, attempt_id, _EVIDENCE_CAMPAIGN_STATUSES)
            late = late_importable(row)
            if row["phase"] not in ("executing", "route_started") and not late:
                raise Conflict("Salad attempt has no running route to record.")
            if row["route_id"] != body.route_id:
                raise Conflict("Outcome names a route this attempt did not start.")
            if late and row["waiting_reason"] == EXIT_UNOBSERVED:
                # Its outcome is recorded; only the exit report is missing. The same receipt again
                # changes nothing (the phase stays ``unknown``, where the runner re-reads the
                # exit); another one never replaces it.
                if row["live_receipt_digest"] != canonical_digest(body.live_receipt):
                    raise Conflict("Salad attempt already has a recorded outcome.")
                return 200, {"attempt_id": row["attempt_id"], "phase": row["phase"]}
            manifest_id = body.manifest_id
            if manifest_id is not None and _partial_without_custody_evidence(
                connection, row, manifest_id, body.live_receipt
            ):
                # Defence in depth (admission is the gate: it needs control's own record of the
                # guardian's custody status): a manifest that lacks declared files is linked only
                # when the recorded receipt agrees, else not linked: no salvage, a clean retry.
                manifest_id = None
            exposure = (
                None
                if body.estimated_exposure is None
                else json.dumps(body.estimated_exposure, sort_keys=True)[:2000]
            )
            guardian_final = (
                None if body.guardian_final is None else _stored_final(body.guardian_final)
            )
            if body.guardian_final is None or body.guardian_final.status not in _TERMINAL_GUARDIAN:
                # A terminal final recorded earlier (a route-lost report) is never erased by an
                # outcome that could not read one.
                guardian_final = _stored_terminal_final(row) or guardian_final
            # The control plane computes the digest and infers no status from the receipt.
            return 200, _salad_move(
                self,
                connection,
                live,
                row,
                {
                    "phase": "outcome_recorded",
                    "live_receipt_json": encoded,
                    "live_receipt_digest": canonical_digest(body.live_receipt),
                    "manifest_id": manifest_id,
                    "provider_id": body.provider_id,
                    "estimated_exposure": exposure,
                    "guardian_final_json": guardian_final,
                },
                "campaign.salad_outcome_recorded",
                {
                    "route_id": body.route_id,
                    "manifest_id": manifest_id,
                    "guardian_final_present": body.guardian_final is not None,
                    # Present only for the sanctioned late import, so every other outcome
                    # event keeps its shape.
                    **({"late_import": True} if late else {}),
                    # ADR 0263: present only when no manifest is linked: the closed reason the
                    # executor journals as ``attempt_ended_without_manifest`` (descriptive only;
                    # the runner still decides the attempt's class and status).
                    **(
                        {
                            NO_MANIFEST_EVENT_FIELD: outcome_reason(
                                body.live_receipt,
                                None
                                if body.guardian_final is None
                                else _final_dump(body.guardian_final),
                            )
                        }
                        if manifest_id is None
                        else {}
                    ),
                },
            )

        return self._mutate(
            worker,
            key,
            "POST",
            f"/worker/campaign-salad/{attempt_id}/outcome",
            digest,
            command,
            audience="worker",
        )

    def list_salad_work(self, worker) -> list[dict[str, Any]]:
        """Read-only: this worker's attempts awaiting a lease, holding one, or executing.

        Every phase in which the executor holds the lease is listed (review and route approval
        included) so it can keep the lease renewed until the route has run. A blocked or paused
        campaign's ``executing`` attempts stay listed (resume, finish, keepalive) and its
        lease-held ones too (``leased`` through ``route_started``), for keepalive only, never
        ``awaiting_lease``: ``campaign_status`` tells the executor
        never to launch them. A late-importable ``unknown`` attempt (``late_importable``) is
        listed so a receipt already on disk can still be recorded (v0.104.0); one whose outcome is
        recorded and which only lacks the worker's exit report also carries ``exit_unobserved``
        (absent otherwise). ``steering_paused``
        tells the executor a running campaign is paused, so it takes no lease for it (ADR 0208
        addendum).
        """
        connection = _connect(self.database_path)
        try:
            rows = connection.execute(
                """SELECT sa.attempt_id, sa.phase, sa.route_id, sa.operation_id, sa.updated_at,
                a.campaign_id, a.stage_key, a.grant_id, a.admitted_attempt_id,
                ss.profile, c.status AS campaign_status,
                EXISTS (SELECT 1 FROM campaign_steering st WHERE st.campaign_id = a.campaign_id
                  AND st.paused = 1) AS steering_paused,
                a.status = 'unknown' AS attempt_held_unknown,
                sa.phase = 'unknown' AND sa.waiting_reason = ? AS exit_unobserved
                FROM campaign_salad_attempts sa
                JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
                JOIN campaigns c ON c.id = a.campaign_id
                JOIN campaign_salad_stages ss
                  ON ss.campaign_id = a.campaign_id AND ss.stage_key = a.stage_key
                JOIN execution_grants g ON g.id = a.grant_id
                WHERE c.org_id = ? AND g.worker_principal_id = ?
                AND (
                  (sa.phase IN ('awaiting_lease','leased','awaiting_review','reviewed',
                    'capability_ready','route_proposed','route_started','executing')
                   AND c.status IN ('running','stopping','cancel_requested')
                   AND NOT (sa.phase = 'awaiting_lease' AND a.status = 'unknown'))
                  OR (sa.phase IN ('leased','awaiting_review','reviewed','capability_ready',
                    'route_proposed','route_started','executing')
                   AND c.status IN ('blocked','paused_delegation_lapsed'))
                  OR (sa.phase = 'unknown' AND sa.waiting_reason IN (?, ?)
                   AND a.status = 'unknown' AND a.settled_cents IS NULL
                   AND g.status IN ('active','cancel_requested')
                   AND c.status IN ('running','stopping','cancel_requested','blocked',
                     'paused_delegation_lapsed'))
                )
                ORDER BY sa.updated_at, sa.attempt_id""",
                (EXIT_UNOBSERVED, worker["org_id"], worker["id"], SILENT_EXECUTOR, EXIT_UNOBSERVED),
            ).fetchall()
            work = [dict(row) for row in rows]
            for item in work:
                if item.pop("exit_unobserved"):
                    item["exit_unobserved"] = True
                # ADR 0234: an attempt whose outcome is unknown, in a campaign that keeps
                # running beside it, is listed as its blocked campaign's would be (keepalive and
                # observation only, never a lease or a launch).
                if (
                    item.pop("attempt_held_unknown")
                    and item["phase"] != "unknown"
                    and item["campaign_status"] in ("running", "stopping")
                ):
                    item["campaign_status"] = "blocked"
                    continue
                # A route a sibling's failure stopped before it started is listed as held:
                # the executor keeps it alive for the runner's release and never launches it.
                if item["phase"] == "route_started" and attempt_held(
                    connection, item["attempt_id"]
                ):
                    item["campaign_status"] = HELD_CAMPAIGN_STATUS
            return work
        finally:
            connection.close()
