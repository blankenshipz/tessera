"""Compute-vendor route provider: a campaign stage on a rented GPU.

One instance is one operator-configured provider id bound to one compute vendor
(``compute_vendors``). It is never built in: the module registers nothing on import, and only an
operator file that names it under ``plugins`` loads it::

    {"plugins": {"tessera_control.campaign_provider_vendor": {
        "providers": [{"id": "runpod-gpu", "vendor": "runpod", "worker_principal_id": "...",
                       "execution": {...}}]}}}

RunPod is the only vendor a campaign stage may be placed on. It enforces the deadline itself,
reports the container's exit code and reports the billed cost; the stage's outputs come back
through the worker's ordinary output custody. Any other vendor may be configured, so that an
operator sees it listed, but every stage on it is refused with the reason
``unplaceable_reason`` states.

How an attempt runs:

- **Launch.** The binding (name and absolute deadline) goes into the launch ledger, then into a
  control event, and only then is the vendor asked. The pod gets the control URL, its grant id
  and the worker credential, takes the grant's lease and delivers outputs as any worker does.
- **Observe.** Success needs the vendor's exit code 0, the worker's confirmed exit and a complete
  output manifest. The vendor receipt that ended the attempt is kept in a control event, and
  every later read of the outcome uses that event.
- **Remove.** Never done here. The ledger row is marked ``cleanup_pending`` and the watchdog
  (``compute_vendor_watchdog``), a separate process, deletes the workload and proves it gone.
- **Settle.** Only the vendor's final bill, read after the watchdog closed the ledger row; or
  zero when the ledger proves that nothing was created.

Every vendor call runs on a background thread: a runner tick starts it, and a later tick takes
its result. Without an ``execution`` section ``prepare`` refuses the stage before anything is
reserved. Nothing here reports a result or a cost that no vendor gave.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Annotated, Any, ClassVar

from pydantic import Field, ValidationError, field_validator, model_validator

from . import execution_frames as frames
from .campaign_provider_worker import (
    WORKER_STEPS,
    OutputLimitsConfig,
    PrincipalStr,
    ProviderIdStr,
    _Strict,
)
from .campaign_providers import (
    DefaultHooks,
    GrantRequest,
    Observation,
    OutputLimits,
    PlacementCapability,
    PrepareResult,
    ProviderDescriptor,
    RunnerServices,
    Settlement,
    Waiting,
    get_provider,
    register_provider,
    replace_provider,
    validate_provider,
)
from .campaign_slot_reclaim import VENDOR_LAUNCH_EVENT
from .campaign_steps import StepFailed
from .compute_vendor_bridge import (
    VENDOR_EVIDENCE_KIND,
    final_settlement_of,
    observation_of,
    outcome_of,
)
from .compute_vendor_bridge import placement_capability as vendor_placement_capability
from .compute_vendor_errors import ComputeVendorError
from .compute_vendor_ledger import (
    BOUND,
    CLEANUP_PENDING,
    LAUNCHED,
    SETTLED,
    UNCERTAIN,
    LaunchLedger,
    LedgerEntry,
    LedgerError,
)
from .compute_vendor_money import SpendCaps
from .compute_vendor_ops import (
    PROVISIONING_ALLOWANCE_SECONDS,
    bind_launch,
    launch_workload,
    observe_workload,
    reconcile_launch,
)
from .compute_vendor_receipts import FileReceiptSink, ReceiptError, ReceiptSink, VendorReceipt
from .compute_vendor_secrets import resolve_credential
from .compute_vendors import (
    BUILTIN_VENDOR_MODULES,
    MIN_RUNTIME_SECONDS,
    ComputeVendorAdapter,
    CostObservation,
    CredentialRef,
    GpuTier,
    LaunchBinding,
    LaunchSpec,
    OperatorLimits,
    ResourceProfile,
    Termination,
    VendorEntry,
    VendorUnavailable,
    WorkloadObservation,
    load_vendors_file,
    open_vendor,
    parse_utc,
    parse_vendors,
)
from .grant_release import campaign_actor
from .models import ExecutionSpec
from .runtime_packages import kubernetes_package_refusal
from .store import Conflict, Forbidden, Store, canonical_digest

log = logging.getLogger(__name__)

VENDOR_ROUTE_KIND = "vendor_route"
# Not ``docker-gpu-v1``: that runtime promises a container without a network on a worker's own
# host, which a rented machine does not give.
VENDOR_RUNTIME = "vendor-workload-v1"
MAX_VENDOR_PROVIDERS = 16

PLACEABLE_VENDORS = frozenset({"runpod"})
UNPLACEABLE_VENDORS: Mapping[str, str] = MappingProxyType(
    {
        "vast": (
            "vendor_reports_no_exit_code: Vast.ai does not report the container's exit code, so "
            "a stage's success could not be told from its failure"
        ),
        "lambda": (
            "vendor_reports_no_exit_code: Lambda Cloud rents machines and reports no exit code, "
            "so a stage's success could not be told from its failure"
        ),
        "modal": (
            "vendor_reports_no_billed_cost: Modal reports no final billed cost, and settling a "
            "stage at the quoted upper bound is not supported"
        ),
    }
)
NOT_CONFIGURED = "vendor_execution_not_configured"

# Control events. The launch event is written before the vendor is asked for anything; the exit
# event holds the vendor receipt that ended the attempt; the bill event the final amount.
VENDOR_EXIT_EVENT = "campaign.vendor_exit_observed"
VENDOR_BILL_EVENT = "campaign.vendor_billed"

OBSERVE_SECONDS = 30.0
LAUNCH_RETRY_SECONDS = 60.0
BILL_SECONDS = 300.0
# A tick may write the ledger; it must not wait long for the watchdog's lock.
LEDGER_WAIT_SECONDS = 2.0
VENDOR_THREADS = 4
MIN_PROVISIONING_SECONDS = 60
GRANT_MARGIN_SECONDS = 30  # left between the workload's deadline and its grant's expiry
# How long a revoked worker may take to report its exit before its workload is removed.
CANCEL_GRACE_SECONDS = 120
# How long after its deadline a workload in a state nobody recognizes is still waited for.
UNKNOWN_STATE_SECONDS = 300
# With no billing record at all this long after the removal, a person's figure is accepted.
BILL_ABSENT_SECONDS = 86400
# Ledger reasons of a launch that gave no workload to follow.
LAUNCH_REFUSED, LAUNCH_FAILED = "launch_refused", "launch_failed"
LAUNCH_UNCERTAIN = "launch_uncertain"
_NO_LAUNCH = frozenset({LAUNCH_REFUSED, LAUNCH_FAILED, LAUNCH_UNCERTAIN})
NO_COST = CostObservation(None, None, None, None, "unknown", False, None)

# What the pod's image reads. Only the credential is secret.
ENV_CONTROL_URL = "TESSERA_CONTROL_URL"
ENV_GRANT_ID = "TESSERA_GRANT_ID"
ENV_ADMITTED_ATTEMPT_ID = "TESSERA_ADMITTED_ATTEMPT_ID"
ENV_EXECUTION_ADAPTER = "TESSERA_EXECUTION_ADAPTER"
ENV_WORKER_CREDENTIAL = "TESSERA_WORKER_CREDENTIAL"
EXECUTION_ADAPTER = "kubernetes-job"  # the package profile ``execution_spec`` pins

_EVENT_SQL = """SELECT payload_json FROM events WHERE event_type=?
    AND json_extract(payload_json, '$.attempt_id')=?
    AND +project_id=(SELECT c.project_id FROM campaigns c JOIN campaign_stage_attempts a
        ON a.campaign_id=c.id WHERE a.id=?) ORDER BY cursor DESC LIMIT 1"""


def unplaceable_reason(vendor_id: str) -> str | None:
    """Why no campaign stage may run on the vendor, or None when one may. Fail closed: a vendor
    nobody decided on is refused."""
    if vendor_id in PLACEABLE_VENDORS:
        return None
    return UNPLACEABLE_VENDORS.get(
        vendor_id, "vendor_not_admitted: the vendor was not admitted for campaign stages"
    )


# -- the vendor side: everything that may block ------------------------------------------------


@dataclass(frozen=True)
class LaunchOutcome:
    """The workload's id, or the closed code of why there is none."""

    external_id: str | None
    refusal: str | None = None


class _Capture:
    """A receipt sink that keeps the last receipt it wrote."""

    def __init__(self, sink: ReceiptSink) -> None:
        self._sink = sink
        self.last: VendorReceipt | None = None

    def append(self, receipt: VendorReceipt) -> str:
        digest = self._sink.append(receipt)
        self.last = receipt
        return digest

    def last_digest(self, token: str) -> str | None:
        return self._sink.last_digest(token)


class VendorExecution:
    """The ledger, the receipts and the vendor of one provider instance.

    ``launch``, ``observe`` and ``billed`` call the vendor and may take minutes; the provider
    runs them on ``submit``'s thread only. There is no stop and no delete here: those belong to
    the watchdog."""

    def __init__(
        self,
        *,
        ledger: LaunchLedger,
        sink: ReceiptSink,
        limits: OperatorLimits,
        profile: ResourceProfile,
        open_adapter: Callable[[], ComputeVendorAdapter],
        control_url: str,
        worker_credential: Callable[[], str],
        provisioning_allowance_seconds: int = PROVISIONING_ALLOWANCE_SECONDS,
        submit: Callable[[Callable[[], Any]], Future] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ledger, self.sink, self.limits, self.profile = ledger, sink, limits, profile
        self.open_adapter = open_adapter
        self.control_url, self.worker_credential = control_url, worker_credential
        self.provisioning_allowance_seconds = provisioning_allowance_seconds
        self.now, self.clock = now, clock
        self._timing: dict[str, Any] = {"now": now, "sleep": sleep, "clock": clock}
        self._threads: ThreadPoolExecutor | None = None
        self.submit = submit or self._submit

    def _submit(self, work: Callable[[], Any]) -> Future:
        if self._threads is None:
            self._threads = ThreadPoolExecutor(VENDOR_THREADS, "compute-vendor")
        return self._threads.submit(work)

    def spec(self, stage: Any, attempt: Mapping[str, Any]) -> LaunchSpec:
        """The image's own entrypoint is the worker; the stage's argv is what it is given."""
        return LaunchSpec(
            image=stage.image,
            profile=self.profile,
            max_runtime_seconds=max(MIN_RUNTIME_SECONDS, stage.max_duration_seconds),
            command=tuple(stage.argv),
            env={
                ENV_CONTROL_URL: self.control_url,
                ENV_GRANT_ID: attempt["grant_id"],
                ENV_ADMITTED_ATTEMPT_ID: attempt["admitted_attempt_id"],
                ENV_EXECUTION_ADAPTER: EXECUTION_ADAPTER,
                ENV_WORKER_CREDENTIAL: self.worker_credential(),
            },
            secret_env_names=frozenset({ENV_WORKER_CREDENTIAL}),
        )

    def close_unlaunched(self, token: str, reason: str) -> None:
        """Close a row whose launch provably created nothing."""
        self.ledger.mark_settled(
            token,
            {
                "cents": 0,
                "basis": "unclaimed_zero",
                "final": True,
                "settled_by": "campaign-provider-vendor",
                "reason": reason,
                "removed": [],
            },
        )

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, caps: SpendCaps
    ) -> LaunchOutcome | None:
        """Create the workload at most once; None: nothing was created and it may be tried again.

        ``uncertain`` is written before the vendor is asked, so ``bound`` always means that no
        one asked. After a lost answer the workload is looked up, never created again."""
        token = binding.token
        entry = self.ledger.get(token)
        if entry is None or entry.state not in (BOUND, UNCERTAIN):
            return None  # the caller reads the row again
        adapter = self.open_adapter()
        rate = found = None
        if entry.state == BOUND:
            self.ledger.update(token, UNCERTAIN)
            try:
                result = launch_workload(
                    adapter, spec, binding, caps, self.limits, self.sink, **self._timing
                )
                found = result.external_id
                rate = None if result.quote is None else result.quote.hourly_rate_usd
            except ComputeVendorError as error:
                if error.external_id is not None:
                    self.ledger.update(
                        token, CLEANUP_PENDING, external_id=error.external_id, reason=LAUNCH_FAILED
                    )
                    return LaunchOutcome(None, error.code)
                if not error.effect_unknown:
                    if error.retryable and self._may_retry(spec, binding):
                        self.ledger.update(token, BOUND)
                        return None
                    self.close_unlaunched(token, LAUNCH_REFUSED)
                    return LaunchOutcome(None, error.code)
        if found is None:
            seen = reconcile_launch(adapter, binding, self.sink, **self._timing)
            if seen is None:
                self.ledger.update(token, CLEANUP_PENDING, reason=LAUNCH_UNCERTAIN)
                return LaunchOutcome(None, LAUNCH_UNCERTAIN)
            found = seen.external_id
        self.ledger.update(
            token,
            LAUNCHED,
            external_id=found,
            receipt_digest=self.sink.last_digest(token),
            quoted_rate_usd=rate,
        )
        return LaunchOutcome(found)

    def _may_retry(self, spec: LaunchSpec, binding: LaunchBinding) -> bool:
        """The deadline is fixed, so a late launch must still leave the stage its whole time."""
        left = (binding.deadline - self.now()).total_seconds()
        return left - LAUNCH_RETRY_SECONDS >= spec.max_runtime_seconds

    def observe(
        self, binding: LaunchBinding, external_id: str
    ) -> tuple[WorkloadObservation, VendorReceipt]:
        capture = _Capture(self.sink)
        found = observe_workload(self.open_adapter(), binding, external_id, capture, **self._timing)
        assert capture.last is not None
        return found, capture.last

    def billed(self, entry: LedgerEntry, external_ids: tuple[str, ...]) -> CostObservation:
        """The sum of the workloads' bills; final only when every one of them is."""
        assert entry.settled_at is not None
        adapter = self.open_adapter()
        costs = [
            adapter.billed_cost(  # type: ignore[attr-defined] - with ``billed_cost`` only
                external_id, entry.binding.bound_at, entry.settled_at
            )
            for external_id in external_ids
        ]
        if any(cost.basis != "vendor_billed" or cost.billed_cents is None for cost in costs):
            return NO_COST
        return CostObservation(
            None,
            None,
            None,
            sum(cost.billed_cents or 0 for cost in costs),
            "vendor_billed",
            all(cost.final for cost in costs),
            None,
        )


def _receipt_of(body: Any) -> VendorReceipt | None:
    try:
        return VendorReceipt(**body)
    except (TypeError, ValueError):
        return None


def _observation_of_receipt(receipt: VendorReceipt) -> WorkloadObservation:
    """The observation exactly as the receipt recorded it."""
    raw = dict(receipt.observation or {})
    ended = raw.pop("termination")
    return WorkloadObservation(
        **{
            **raw,
            "termination": None if ended is None else Termination(**ended),
            "cost": CostObservation(**raw["cost"]),
        }
    )


class VendorRouteProvider(DefaultHooks):
    """One vendor provider instance. ``DefaultHooks`` leaves out ``create_claim_state`` on
    purpose: whether a launch created anything is the ledger's to say, not the control
    database's, so the runner never closes an attempt here as unclaimed by itself."""

    # A stage carries no vendor settings; hardware and price limits are the operator's.
    config_model: ClassVar[None] = None

    def __init__(
        self,
        descriptor: ProviderDescriptor,
        vendor_id: str,
        execution: Callable[[], VendorExecution] | None = None,
    ) -> None:
        """``execution`` is called once, when a stage first needs it: a process that only
        validates campaigns opens no ledger and reads no credential."""
        if descriptor.kind != VENDOR_ROUTE_KIND:
            raise ValueError(f"a vendor provider's kind must be {VENDOR_ROUTE_KIND}")
        self.descriptor = descriptor
        self.vendor_id = vendor_id
        self._open_execution = execution
        self._execution: VendorExecution | None = None
        # Vendor calls in flight, and when each may be made again, by (what, attempt id).
        self._calls: dict[tuple[str, str], Future] = {}
        self._due: dict[tuple[str, str], float] = {}

    # -- placement --------------------------------------------------------------------

    def unplaceable_reason(self) -> str | None:
        return unplaceable_reason(self.vendor_id)

    def placement_capability(self, stage: Any) -> PlacementCapability:
        return vendor_placement_capability()

    def _refusal(self, stage: Any) -> str | None:
        reason = self.unplaceable_reason()
        if reason is None:
            return None
        return (
            f"Stage {stage.key}: provider {self.descriptor.provider_id} (compute vendor "
            f"{self.vendor_id}) cannot run campaign stages: {reason}"
        )

    # -- submit / approve -------------------------------------------------------------

    def validate_stage(self, stage: Any) -> None:
        """Refuse at submit, approve and placement (``provider_invalid``), the vendor first."""
        refusal = self._refusal(stage)
        if refusal is not None:
            raise ValueError(refusal)
        label = f"Stage {stage.key}"
        # Refused rather than ignored: none of these reaches a vendor workload.
        for name in ("env", "egress", "scratch_bytes"):
            if getattr(stage, name, None) is not None:
                raise ValueError(f"{label}: {name} is not supported on a compute vendor")
        if stage.max_exposure_cents < 1:
            raise ValueError(f"{label}: a compute vendor stage needs max_exposure_cents >= 1")
        # The worker in the pod gets the Kubernetes-job package: what that refuses would only
        # fail after a paid launch.
        refused = kubernetes_package_refusal(list(stage.argv), stage.max_duration_seconds)
        if refused is not None:
            raise ValueError(f"{label}: {refused}")
        ttl = getattr(stage, "grant_ttl_seconds", None)
        if ttl is not None and ttl < self._least_grant_seconds(stage):
            raise ValueError(
                f"{label}: grant_ttl_seconds must be at least {self._least_grant_seconds(stage)}: "
                "the run, its provisioning and a margin must end before the grant does"
            )

    @staticmethod
    def _least_grant_seconds(stage: Any) -> int:
        runtime = max(MIN_RUNTIME_SECONDS, stage.max_duration_seconds)
        return runtime + MIN_PROVISIONING_SECONDS + GRANT_MARGIN_SECONDS

    def check_stage(self, connection: sqlite3.Connection, project_id: str, stage: Any) -> None:
        refusal = self._refusal(stage)
        if refusal is not None:
            raise Conflict(refusal)
        project = connection.execute(
            "SELECT org_id FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if project is None:
            raise Conflict("Campaign project was not found.")
        principal = {"id": self.descriptor.worker_principal_id, "org_id": project["org_id"]}
        try:
            worker = Store._live_principal(connection, principal, audience="worker")
        except Forbidden:
            raise Conflict("Campaign worker is not registered.") from None
        if (
            worker["kind"] != "worker"
            or worker["role"] != "agent"
            or worker["project_id"] != project_id
        ):
            raise Conflict("Campaign worker is not authorized for this project.")

    def execution_spec(self, stage: Any, input_digest: str) -> dict[str, Any]:
        """The remote plan profile, as Salad's: a local worker must never be able to run the
        stage on its own host and report it as the vendor's."""
        return ExecutionSpec(
            argv=list(stage.argv),
            input_snapshot_digest=input_digest,
            pinned_skill_digests=[],
            output_paths=list(stage.output_paths),
            profile="kubernetes-opencode",
            network_enabled=False,
            max_output_bytes=stage.max_output_bytes,
        ).model_dump(mode="json")

    # -- submit -----------------------------------------------------------------------

    def prepare(self, rt: RunnerServices, ctx: Any, key: str) -> PrepareResult:
        """Fails the stage before any reservation, grant or hold when nothing could launch it."""
        if self._open_execution is None:
            raise StepFailed(
                "prepare",
                NOT_CONFIGURED,
                f"{NOT_CONFIGURED}: {self.descriptor.provider_id} has no execution section",
            )
        try:
            self._run().worker_credential()
        except (LedgerError, ReceiptError, VendorUnavailable, ValueError) as error:
            if str(error) == "ledger_busy":
                raise Waiting("the launch ledger is busy") from None
            # Every message of these is fixed text: no path, name or value.
            raise StepFailed("prepare", "vendor_execution_unavailable", str(error)) from None
        return "ready"

    def issue_grant(self, stage: Any, expires_not_after: str | None = None) -> GrantRequest:
        """The grant the stage's worker principal needs; pure."""
        return GrantRequest(
            worker_principal_id=self.descriptor.worker_principal_id,
            ttl_seconds=stage.grant_ttl_seconds,
            expires_not_after=expires_not_after,
        )

    def grant_request(self, rt: RunnerServices, ctx: Any, stage: Any) -> GrantRequest:
        approval = getattr(ctx, "approval", None)
        return self.issue_grant(stage, approval["expires_at"] if approval else None)

    def after_admit(self, rt: RunnerServices, ctx: Any, attempt: Mapping[str, Any]) -> None:
        return None

    # -- the execution side ----------------------------------------------------------------

    def _run(self) -> VendorExecution:
        if self._open_execution is None:
            raise Waiting(f"{NOT_CONFIGURED} ({self.descriptor.provider_id})")
        if self._execution is None:
            self._execution = self._open_execution()
        return self._execution

    def _ready(self) -> VendorExecution:
        """The execution side for an attempt that already exists: a ledger that cannot be opened
        now makes it wait, it never fails a workload that may be running."""
        try:
            return self._run()
        except (LedgerError, ReceiptError, VendorUnavailable, ValueError) as error:
            raise Waiting(f"the vendor execution side is unavailable: {error}") from None

    def _call(self, what: str, attempt_id: str, work: Callable[[], Any], every: float) -> Any:
        """``work``'s result, made on another thread at most once per ``every`` seconds.

        Waiting until it is there, and also when it failed: a vendor or ledger that does not
        answer says nothing about the workload."""
        run, key = self._ready(), (what, attempt_id)
        call = self._calls.get(key)
        if call is None:
            if run.clock() < self._due.get(key, float("-inf")):
                raise Waiting(f"the next vendor {what} is not due yet")
            call = self._calls[key] = run.submit(work)
        if not call.done():
            raise Waiting(f"a vendor {what} is in progress")
        del self._calls[key]
        self._due[key] = run.clock() + every
        try:
            return call.result()
        except Exception as error:  # noqa: BLE001 - class only: a message could quote a request
            code = getattr(error, "code", None)
            log.warning("vendor %s failed: %s %s", what, type(error).__name__, code)
            raise Waiting(f"the vendor {what} failed ({type(error).__name__})") from None

    def _event(self, read: Any, event_type: str, attempt_id: str) -> dict[str, Any] | None:
        """The attempt's last event of the type; ``read`` is the runner or a connection."""
        params = (event_type, attempt_id, attempt_id)
        if isinstance(read, sqlite3.Connection):
            row = read.execute(_EVENT_SQL, params).fetchone()
        else:
            row = read.one(_EVENT_SQL, params)
        return None if row is None else json.loads(row["payload_json"])

    def _binding(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> LaunchBinding | None:
        """The attempt's launch binding; None: no launch was ever begun."""
        event = self._event(rt, VENDOR_LAUNCH_EVENT, attempt["id"])
        return None if event is None else LaunchBinding(**event["binding"])

    def _entry(self, binding: LaunchBinding) -> LedgerEntry | None:
        try:
            return self._ready().ledger.get(binding.token)
        except LedgerError as error:
            raise Waiting(f"the launch ledger cannot be read: {error}") from None

    def _hand_over(self, entry: LedgerEntry, reason: str) -> None:
        """Give the workload to the watchdog, which deletes it and proves it gone. One ledger
        write; the vendor is not called. If it fails the caller's next tick, or at the latest the
        deadline in the row, does the same."""
        if entry.state in (CLEANUP_PENDING, SETTLED):
            return
        try:
            self._ready().ledger.update(entry.token, CLEANUP_PENDING, reason=reason)
        except LedgerError as error:
            log.warning("vendor hand-over failed: %s", error)

    # -- poll -------------------------------------------------------------------------

    def advance(self, rt: RunnerServices, ctx: Any, stage_row: Mapping, attempt: Mapping) -> bool:
        return self.collect(rt, ctx, stage_row, attempt)

    def collect(self, rt: RunnerServices, ctx: Any, stage_row: Mapping, attempt: Mapping) -> bool:
        """Bind, launch, then observe the workload until the vendor says it ended."""
        run = self._ready()
        binding = self._binding(rt, attempt)
        if binding is None:
            return self._bind(rt, ctx, attempt)
        entry = self._entry(binding)
        if entry is None:
            # The row is written before the event, so it was lost. Nothing can be proved any more.
            rt.set_attempt(
                attempt["id"],
                status="unknown",
                failure_class="observed_unknown",
                failure_detail="the launch ledger has no row for this attempt's vendor launch",
            )
            return True
        closed = entry.state in (CLEANUP_PENDING, SETTLED)
        if closed and (entry.external_id is None or entry.reason in _NO_LAUNCH):
            raise StepFailed(
                "launch_vendor_workload",
                "vendor_launch_failed",
                f"the vendor launch gave no workload ({entry.reason or 'closed'})",
            )
        if entry.external_id is None:
            return self._launch(rt, run, binding, attempt)
        found, receipt = self._call(
            "observe",
            attempt["id"],
            lambda: run.observe(binding, entry.external_id),  # type: ignore[arg-type]
            OBSERVE_SECONDS,
        )
        return self._observed(rt, ctx, attempt, entry, found, receipt)

    def _bind(self, rt: RunnerServices, ctx: Any, attempt: Mapping[str, Any]) -> bool:
        """Fix the launch's name and deadline: the ledger row first, then the control event. The
        vendor is asked on a later tick, so neither can be missing for a workload that exists."""
        run, stage = self._ready(), rt.stage_for(attempt)
        try:
            spec = run.spec(stage, attempt)
        except VendorUnavailable as error:
            raise Waiting(str(error)) from None
        now = run.now()
        grant = rt.one("SELECT * FROM execution_grants WHERE id=?", (attempt["grant_id"],))
        assert grant is not None
        left = int((rt.parse_utc(grant["expires_at"]) - now).total_seconds())
        allowance = min(
            run.provisioning_allowance_seconds,
            left - GRANT_MARGIN_SECONDS - spec.max_runtime_seconds,
        )
        if grant["status"] != "active" or allowance < MIN_PROVISIONING_SECONDS:
            raise StepFailed(
                "launch_vendor_workload",
                "vendor_grant_too_short",
                "the grant ends before a workload launched now could finish",
            )
        binding = bind_launch(
            self.vendor_id,
            attempt["id"],
            0,
            spec,
            now=now,
            provisioning_allowance_seconds=allowance,
        )
        try:
            # A crash between the two writes left a row nobody launched: use its deadline.
            known = run.ledger.get(binding.token)
            if known is None:
                known = run.ledger.record_binding(binding)
        except LedgerError as error:
            raise Waiting(f"the launch ledger cannot be written: {error}") from None
        binding = known.binding
        with rt.connection() as connection:
            rt.hold_lease(connection)
            live = connection.execute(
                """SELECT 1 FROM campaign_stage_attempts a
                JOIN campaigns c ON c.id=a.campaign_id
                JOIN execution_grants g ON g.id=a.grant_id AND g.project_id=c.project_id
                WHERE a.id=? AND a.status='admitted' AND a.settled_cents IS NULL
                AND c.status='running' AND g.status='active'""",
                (attempt["id"],),
            ).fetchone()
            if live is None:
                raise Waiting("the attempt may no longer launch")
            rt.record_event(
                connection,
                ctx.campaign,
                VENDOR_LAUNCH_EVENT,
                {
                    "stage_key": attempt["stage_key"],
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "provider_id": self.descriptor.provider_id,
                    "compute_vendor": self.vendor_id,
                    "binding": binding.to_json(),
                },
            )
        return True

    def _launch(
        self,
        rt: RunnerServices,
        run: VendorExecution,
        binding: LaunchBinding,
        attempt: Mapping[str, Any],
    ) -> bool:
        try:
            spec = run.spec(rt.stage_for(attempt), attempt)
        except VendorUnavailable as error:
            raise Waiting(str(error)) from None
        hold = int(attempt["hold_cents"])
        caps = SpendCaps(per_launch_cents=hold, remaining_budget_cents=hold)
        outcome = self._call(
            "launch",
            attempt["id"],
            lambda: run.launch(spec, binding, caps),
            LAUNCH_RETRY_SECONDS,
        )
        if outcome is None:
            raise Waiting("the vendor launch will be tried again")
        if outcome.external_id is None:
            raise StepFailed(
                "launch_vendor_workload",
                "vendor_launch_failed",
                f"{self.vendor_id} launched nothing to follow: {outcome.refusal}",
            )
        return True

    def _observed(
        self,
        rt: RunnerServices,
        ctx: Any,
        attempt: Mapping[str, Any],
        entry: LedgerEntry,
        found: WorkloadObservation,
        receipt: VendorReceipt,
    ) -> bool:
        """Act on one observation. The vendor was read before control: a workload that has ended
        sends control nothing more, so what control lacks now it will never get."""
        outcome = outcome_of(found)
        overdue = (self._ready().now() - entry.binding.deadline).total_seconds()
        waits = found.state == "unknown" and overdue < UNKNOWN_STATE_SECONDS
        seen = rt.observe_grant_state(attempt)
        operation_id = seen["operation_id"]
        if outcome == "running" or waits:
            if operation_id is None or attempt["status"] == "running":
                raise Waiting(f"{self.vendor_id} reports {found.state}")
            rt.set_attempt(attempt["id"], status="running", operation_id=operation_id)
            return True
        exit_code = None if found.termination is None else found.termination.exit_code
        manifest = seen["manifest"]
        problem = None
        if seen["grant"]["status"] == "reconciled":
            problem = "observed_unknown", "grant was reconciled outside the campaign"
        elif outcome == "unknown":
            problem = (
                "observed_unknown",
                f"{self.vendor_id} reports {found.state} without an exit code",
            )
        elif not self._exit_confirmed(seen):
            problem = (
                "observed_unknown",
                f"{self.vendor_id} reports {found.state} (exit code {exit_code}) but the worker "
                "never confirmed its exit to control",
            )
        elif outcome == "succeeded" and (manifest is None or seen["manifest_partial"]):
            problem = "missing_manifest", "exit code 0 without a complete output manifest"
        fields: dict[str, Any] = {"operation_id": operation_id, "exit_code": exit_code}
        if problem is not None:
            fields |= {
                "status": "unknown",
                "failure_class": problem[0],
                "failure_detail": problem[1],
            }
        else:
            fields |= {
                "status": "exited",
                "manifest_id": manifest["id"] if manifest else None,
                "manifest_digest": manifest["manifest_digest"] if manifest else None,
            }
        with rt.connection() as connection:
            rt.hold_lease(connection)
            rt.record_event(
                connection,
                ctx.campaign,
                VENDOR_EXIT_EVENT,
                {
                    "stage_key": attempt["stage_key"],
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "provider_id": self.descriptor.provider_id,
                    "compute_vendor": self.vendor_id,
                    "vendor_outcome": outcome,
                    "resolved": problem is None,
                    "receipt_digest": receipt.digest,
                    "receipt": receipt.body(),
                },
            )
            rt.touch(connection, "campaign_stage_attempts", "id=?", (attempt["id"],), **fields)
            if problem is None:
                # No run receipt exists for a pod, so the vendor's receipt is what ends the frame.
                self._end_frame(
                    connection,
                    attempt,
                    "succeeded" if outcome == "succeeded" else "failed",
                    receipt.digest,
                    rt.stamp(),
                )
        self._hand_over(entry, "exit_observed")
        return True

    @staticmethod
    def _exit_confirmed(seen: Mapping[str, Any]) -> bool:
        known = seen["reconciliation"]
        return bool(
            seen["operation_id"] is not None
            and known
            and known["observed_state"] == "exited"
            and known["termination_confirmed"]
        )

    @staticmethod
    def _frame(
        connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, frames.Tenant, str]:
        """The attempt's frame, its tenant and the principal the runner acts as."""
        row = connection.execute(
            "SELECT id, org_id, project_id FROM campaigns WHERE id=?", (attempt["campaign_id"],)
        ).fetchone()
        tenant = frames.Tenant(row["org_id"], row["project_id"])
        principal = campaign_actor(connection, row["id"])
        assert principal is not None
        return frames.frame_for_attempt(connection, attempt["id"], tenant), tenant, principal

    def _end_frame(
        self,
        connection: sqlite3.Connection,
        attempt: Mapping[str, Any],
        outcome: str,
        evidence_digest: str,
        now: str,
    ) -> None:
        frame, tenant, principal = self._frame(connection, attempt)
        if frame is None or frame["state"] != "running":
            return
        frames.drive_to(
            connection,
            frame["frame_id"],
            tenant,
            outcome,
            trigger="vendor_exit_observed",
            actor=frames.Actor("runner", principal),
            now=now,
            evidence_digest=evidence_digest,
            fields={"outcome": outcome, "outcome_evidence_digest": evidence_digest},
        )

    def observe(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Observation:
        """The outcome from the recorded vendor receipt, never from a new vendor read."""
        event = self._event(rt, VENDOR_EXIT_EVENT, attempt["id"])
        receipt = None if event is None else _receipt_of(event["receipt"])
        if receipt is None or not self._is_evidence(receipt, attempt):
            return Observation("unknown", "observed_unknown", "no vendor observation is recorded")
        live = receipt.evidence_class == "live"
        seen = observation_of(
            _observation_of_receipt(receipt),
            evidence_kind=VENDOR_EVIDENCE_KIND if live else None,
            evidence_digest=receipt.digest if live else None,
        )
        if seen.outcome == "succeeded" and not attempt["manifest_id"]:
            return replace(
                seen,
                outcome="unknown",
                failure_class="missing_manifest",
                detail="exit code 0 without a complete output manifest",
            )
        if seen.exit_code:
            transient = seen.exit_code in rt.stage_for(attempt).retry.transient_exit_codes
            return replace(
                seen,
                outcome="failed_transient" if transient else "failed_permanent",
                failure_class="t2_declared_exit_code" if transient else "undeclared_exit_code",
                detail=f"exit_code:{seen.exit_code}",
            )
        return seen

    # -- cancel -----------------------------------------------------------------------

    def cancel(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        """True only once the workload is proved gone and the grant is reconciled."""
        return self.release(rt, ctx, key, attempt) and self.reconcile(rt, ctx, key, attempt)

    def release(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        """Revoke the grant and hand the workload to the watchdog; True once the ledger shows it
        gone. It never calls the vendor and never waits for the removal.

        A worker that holds the lease gets ``CANCEL_GRACE_SECONDS`` to stop and report its exit:
        without that report only a person can reconcile the grant."""
        run = self._ready()
        launching = self._calls.get(("launch", attempt["id"]))
        if launching is not None:
            if not launching.done():
                raise Waiting("a vendor launch is in progress")
            del self._calls[("launch", attempt["id"])]  # the ledger has its result
        seen = rt.observe_grant_state(attempt)
        grant = seen["grant"]
        if grant["status"] == "active":
            rt.revoke_grant(ctx, key, dict(attempt), grant)
            grant = rt.observe_grant_state(attempt)["grant"]
        binding = self._binding(rt, attempt)
        if binding is None:
            return True
        entry = self._entry(binding)
        if entry is None:
            raise Waiting("the launch ledger has no row for this attempt's vendor launch")
        if entry.state == SETTLED:
            return True
        if entry.state == BOUND:
            try:
                run.close_unlaunched(entry.token, "attempt_ended")
            except LedgerError as error:
                raise Waiting(f"the launch ledger cannot be written: {error}") from None
            return True
        waited = (rt.now() - rt.parse_utc(grant["updated_at"])).total_seconds()
        stopping = seen["leases"] and grant["status"] == "cancel_requested"
        if stopping and not self._exit_confirmed(seen) and waited < CANCEL_GRACE_SECONDS:
            return False
        self._hand_over(entry, "attempt_ended")
        return False

    def stop_unknown(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        """A cancelled campaign's unknown attempt: its workload goes to the watchdog. Never
        outstanding, because the ledger row is enough for the removal."""
        binding = self._binding(rt, attempt)
        entry = None if binding is None else self._entry(binding)
        if entry is not None:
            self._hand_over(entry, "attempt_ended")
        return False

    def reconcile(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        """Reconcile the attempt's grant at its settlement; True once that stands."""
        seen = rt.observe_grant_state(attempt)
        grant, number = seen["grant"], attempt["attempt"]
        where = {"grant_id": attempt["grant_id"]}

        def revision() -> int:
            row = rt.one("SELECT revision FROM execution_grants WHERE id=?", (grant["id"],))
            assert row is not None
            return int(row["revision"])

        if grant["status"] == "reconciled":
            settlement = self.settle(rt, attempt)
            cents = settlement.cents
        elif self._exit_confirmed(seen):
            settlement = self.settle(rt, attempt)
            result = rt.step(
                ctx,
                key,
                number,
                "reconcile_grant",
                1,
                lambda: (
                    where,
                    {
                        "expected_revision": revision(),
                        "settlement_cents": settlement.cents,
                        "provider_terminated": True,
                    },
                ),
            )
            cents = int(result.response.get("settlement_cents") or 0)
        else:
            if rt.now() < rt.parse_utc(grant["expires_at"]):
                return False
            if seen["leases"] or seen["operation_id"] or not self._nothing_launched(rt, attempt):
                # A workload may have cost money and no worker confirmed its exit: a person
                # reconciles the grant.
                if attempt["status"] != "unknown":
                    rt.set_attempt(
                        attempt["id"],
                        status="unknown",
                        failure_class="observed_unknown",
                        failure_detail="the vendor workload is gone but the worker never "
                        "confirmed its exit to control",
                    )
                return False
            settlement = final_settlement_of(NO_COST, launched=False)
            result = rt.step(
                ctx,
                key,
                number,
                "reconcile_unattempted",
                1,
                lambda: (where, {"expected_revision": revision()}),
            )
            cents = int(result.response.get("settlement_cents") or 0)
        with rt.connection() as connection:
            rt.settle_attempt(connection, attempt["id"], cents, settlement.basis)
        return True

    # -- cost / settle ----------------------------------------------------------------

    def _closed_entry(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> LedgerEntry | None:
        """The attempt's ledger row once its workload is proved gone; None: never launched.
        Waiting while the row is open, or when it is missing for a launch that was begun."""
        binding = self._binding(rt, attempt)
        if binding is None:
            return None
        entry = self._entry(binding)
        if entry is None:
            raise Waiting("the launch ledger has no row for this attempt's vendor launch")
        if entry.state != SETTLED:
            if self._event(rt, VENDOR_EXIT_EVENT, attempt["id"]) is not None:
                self._hand_over(entry, "exit_observed")
            raise Waiting("the vendor workload is not proved gone yet")
        return entry

    @staticmethod
    def _workloads(entry: LedgerEntry) -> tuple[str, ...]:
        """Every workload the launch is known to have made, a duplicate included."""
        removed = (entry.settlement or {}).get("removed") or ()
        known = () if entry.external_id is None else (entry.external_id,)
        return tuple(dict.fromkeys((*known, *removed)))

    def _nothing_launched(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> bool:
        entry = self._closed_entry(rt, attempt)
        return entry is None or not self._workloads(entry)

    def vendor_cost(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> CostObservation | None:
        """The vendor's bill of the attempt's workload; None: there is none to wait for."""
        if self._open_execution is None:
            return None
        bill = self._event(rt, VENDOR_BILL_EVENT, attempt["id"])
        if bill is not None:  # once final it is read back, so a settlement never changes
            return CostObservation(None, None, None, bill["cents"], "vendor_billed", True, False)
        entry = self._closed_entry(rt, attempt)
        if entry is None or not self._workloads(entry):
            return None
        run, workloads = self._ready(), self._workloads(entry)
        cost = self._call("bill", attempt["id"], lambda: run.billed(entry, workloads), BILL_SECONDS)
        gone = parse_utc(entry.settled_at)
        if cost.basis == "unknown" and gone is not None:
            if (run.now() - gone).total_seconds() >= BILL_ABSENT_SECONDS:
                return None
        return cost

    def settle(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Settlement:
        """The vendor's final bill, zero when the ledger proves nothing was created, or without
        a vendor cost the figure of a grant a person reconciled; otherwise it waits. The runner
        drops ``Settlement.final``, so a cost that is not final must wait here, also when the
        grant is already reconciled."""
        if self._open_execution is not None and self._nothing_launched(rt, attempt):
            billed = final_settlement_of(NO_COST, launched=False)
        else:
            cost = self.vendor_cost(rt, attempt)
            billed = None if cost is None else final_settlement_of(cost, launched=True)
        grant = rt.one(
            "SELECT status, settlement_cents FROM execution_grants WHERE id=?",
            (attempt["grant_id"],),
        )
        recorded = (
            None
            if grant is None or grant["status"] != "reconciled"
            else grant["settlement_cents"]  # None is not known, never zero
        )
        # As Salad's charges: a bill never lowers a higher amount already recorded.
        if billed is not None and (recorded is None or billed.cents >= int(recorded)):
            if self._open_execution is not None and billed.basis == "provider_billed":
                self._record_bill(rt, attempt, billed.cents)
            return billed
        if recorded is None:
            raise Waiting(f"no vendor cost is recorded ({self.descriptor.provider_id})")
        return Settlement(int(recorded), "human_reconcile", True)

    def _record_bill(self, rt: RunnerServices, attempt: Mapping[str, Any], cents: int) -> None:
        """Keep the final bill, and with it the proof that the workload is gone.

        A billable frame that did not succeed settles at ``provider_billed`` only after a
        guardian verdict (ADR 0041). For a vendor workload that guardian is the watchdog: it runs
        apart from the runner and closes a ledger row only on the vendor's own proof of absence.
        The verdict digest covers that closed row and the bill."""
        if self._event(rt, VENDOR_BILL_EVENT, attempt["id"]) is not None:
            return
        entry = self._closed_entry(rt, attempt)
        assert entry is not None
        removal = {
            "token": entry.token,
            "external_ids": list(self._workloads(entry)),
            "settled_at": entry.settled_at,
            "settlement": dict(entry.settlement or {}),
            "receipt_digest": entry.receipt_digest,
        }
        with rt.connection() as connection:
            rt.hold_lease(connection)
            verdict = canonical_digest({"removal": removal, "cents": cents})
            rt.record_event(
                connection,
                rt.campaign(attempt["campaign_id"]),
                VENDOR_BILL_EVENT,
                {
                    "stage_key": attempt["stage_key"],
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "provider_id": self.descriptor.provider_id,
                    "compute_vendor": self.vendor_id,
                    "cents": cents,
                    "removal": removal,
                    "verdict_digest": verdict,
                },
            )
            frame, tenant, principal = self._frame(connection, attempt)
            if (
                frame is not None
                and frame["state"] not in ("succeeded", "settling", "closed")
                and frame["guardian_verdict_digest"] is None
            ):
                frames.record_guardian_verdict(
                    connection,
                    frame["frame_id"],
                    tenant,
                    verdict_digest=verdict,
                    actor=frames.Actor("guardian_verdict", principal),
                    now=rt.stamp(),
                )

    def exposure_open(self, connection: sqlite3.Connection, campaign_id: str) -> bool:
        """A granted attempt on this provider that is not settled may still cost money."""
        row = connection.execute(
            """SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND provider_id=?
            AND grant_id IS NOT NULL AND settled_cents IS NULL LIMIT 1""",
            (campaign_id, self.descriptor.provider_id),
        ).fetchone()
        return row is not None

    def after_tick(self, rt: RunnerServices, ctx: Any) -> None:
        return None

    # -- receipts ---------------------------------------------------------------------

    def vendor_evidence(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> VendorReceipt | None:
        """The ``observe`` receipt that ended the attempt; None: no such receipt is recorded."""
        event = self._event(connection, VENDOR_EXIT_EVENT, attempt["id"])
        return None if event is None else _receipt_of(event["receipt"])

    def _is_evidence(self, receipt: VendorReceipt, attempt: Mapping[str, Any]) -> bool:
        return (
            receipt.kind == "observe"
            and receipt.observation is not None
            and receipt.vendor_id == self.vendor_id
            and receipt.attempt_ref == attempt["id"]
        )

    def receipt_fields(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The vendor receipt of this attempt's own workload, with its evidence class; only a
        ``live`` one is offered as the attempt's evidence. Empty without a receipt."""
        receipt = self.vendor_evidence(connection, attempt)
        if receipt is None or not self._is_evidence(receipt, attempt):
            return {}
        fields: dict[str, Any] = {
            "compute_vendor": self.vendor_id,
            "vendor_receipt": {
                "digest": receipt.digest,
                "evidence_class": receipt.evidence_class,
                "launch_token": receipt.token,
            },
        }
        if receipt.evidence_class == "live":
            fields |= {"evidence_kind": VENDOR_EVIDENCE_KIND, "evidence_digest": receipt.digest}
        return fields


# -- operator configuration ------------------------------------------------------------


_AbsolutePath = Annotated[str, Field(pattern=r"^/[^\x00]{1,1023}$")]


class VendorGpuConfig(_Strict):
    """The hardware of every launch: one exact vendor GPU type, or a VRAM tier."""

    vendor_gpu_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    tier: GpuTier | None = None
    gpu_count: Annotated[int, Field(strict=True, ge=1, le=8)] = 1
    disk_gb: Annotated[int, Field(strict=True, ge=1, le=2000)] = 20
    regions: Annotated[list[str], Field(max_length=16)] = []

    def profile(self) -> ResourceProfile:
        return ResourceProfile(
            gpu_count=self.gpu_count,
            vendor_gpu_id=self.vendor_gpu_id,
            tier=self.tier,
            disk_gb=self.disk_gb,
            regions=tuple(self.regions),
        )

    @model_validator(mode="after")
    def _valid(self) -> VendorGpuConfig:
        self.profile()
        return self


class VendorExecutionConfig(_Strict):
    """What a launch needs. Paths and references only: it holds no credential."""

    vendors_file: _AbsolutePath  # ``tessera.compute-vendors.v1``: vendor credential and limits
    ledger_path: _AbsolutePath  # the watchdog's ``--ledger``
    receipts_path: _AbsolutePath  # the watchdog's ``--receipts``
    control_url: Annotated[str, Field(max_length=2048)]
    worker_credential: CredentialRef
    gpu: VendorGpuConfig
    provisioning_allowance_seconds: Annotated[
        int,
        Field(strict=True, ge=MIN_PROVISIONING_SECONDS, le=PROVISIONING_ALLOWANCE_SECONDS),
    ] = PROVISIONING_ALLOWANCE_SECONDS

    @field_validator("control_url")
    @classmethod
    def _https_origin(cls, value: str) -> str:
        if not re.fullmatch(
            r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?", value
        ):
            raise ValueError("control_url must be an https origin without a path or credentials")
        return value


class VendorProviderConfig(_Strict):
    id: ProviderIdStr
    vendor: str
    worker_principal_id: PrincipalStr
    output_limits: OutputLimitsConfig = OutputLimitsConfig()
    execution: VendorExecutionConfig | None = None

    @field_validator("vendor")
    @classmethod
    def _known_vendor(cls, value: str) -> str:
        if value not in BUILTIN_VENDOR_MODULES:
            raise ValueError("vendor must be one of " + ", ".join(sorted(BUILTIN_VENDOR_MODULES)))
        return value


class VendorProvidersConfig(_Strict):
    """The plugin's section of the operator file. It holds no credential."""

    providers: Annotated[
        list[VendorProviderConfig], Field(min_length=1, max_length=MAX_VENDOR_PROVIDERS)
    ]

    @model_validator(mode="after")
    def _unique_ids(self) -> VendorProvidersConfig:
        if len({item.id for item in self.providers}) != len(self.providers):
            raise ValueError("provider ids must be unique")
        return self


def open_execution(config: VendorExecutionConfig, vendor_id: str) -> VendorExecution:
    """Open the ledger and the receipts, and read the vendor's limits. The vendors file and both
    credentials are read again for each use, so a rotated one is picked up."""

    def entry() -> VendorEntry:
        return parse_vendors(load_vendors_file(config.vendors_file)).entry(vendor_id)

    limits_of = entry()
    if not limits_of.enabled:
        raise VendorUnavailable("the vendor is not enabled")
    return VendorExecution(
        ledger=LaunchLedger(config.ledger_path, lock_wait_seconds=LEDGER_WAIT_SECONDS),
        sink=FileReceiptSink(config.receipts_path),
        limits=limits_of.limits,
        profile=config.gpu.profile(),
        open_adapter=lambda: open_vendor(entry()),
        control_url=config.control_url,
        worker_credential=lambda: resolve_credential(config.worker_credential).reveal(),
        provisioning_allowance_seconds=config.provisioning_allowance_seconds,
    )


def build_provider(item: VendorProviderConfig) -> VendorRouteProvider:
    limits, execution = item.output_limits, item.execution
    return VendorRouteProvider(
        ProviderDescriptor(
            provider_id=item.id,
            kind=VENDOR_ROUTE_KIND,
            runtimes=frozenset({VENDOR_RUNTIME}),
            target=f"vendor_{item.vendor}",
            billable=True,
            third_party=True,
            delegable_steps=WORKER_STEPS,
            output_limits=OutputLimits(
                limits.max_files, limits.max_total_bytes, limits.max_file_bytes
            ),
            worker_principal_id=item.worker_principal_id,
            # Stated, not derived: a vendor may compute on licensed data only under a licence
            # policy naming third_party_shared.
            custody_tier="third_party_shared",
        ),
        item.vendor,
        None if execution is None else lambda: open_execution(execution, item.vendor),
    )


def _parse(section: Any) -> VendorProvidersConfig:
    """A refusal names the field and the rule, never the value: it could be a misplaced key."""
    try:
        return VendorProvidersConfig.model_validate(section)
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        where = [str(part) for part in first["loc"]]
        if first["type"] == "extra_forbidden":
            where[-1] = "(unknown key)"
        text = f"{'.'.join(where) or 'the section'}: {first['msg']}"
    raise ValueError(f"Compute vendor provider config is invalid at {text}")


def register_from_config(section: Mapping[str, Any]) -> None:
    """Register every configured instance (the plugin entry point of ``load_plugin``).

    Every instance is built and checked before any is registered. Loading again replaces the
    instances this module made; an id another provider holds is refused."""
    instances = [build_provider(item) for item in _parse(section).providers]
    replaced = set()
    for instance in instances:
        provider_id = validate_provider(instance).provider_id
        try:
            existing = get_provider(provider_id)
        except KeyError:
            continue
        if not isinstance(existing, VendorRouteProvider):
            raise ValueError(f"Provider already registered: {provider_id}")
        replaced.add(provider_id)
    for instance in instances:
        known = instance.descriptor.provider_id in replaced
        (replace_provider if known else register_provider)(instance)
