"""Synthetic compute vendors for tests and rehearsals: nothing here reaches a network.

``FakeComputeVendor`` is a whole vendor in memory with controllable faults.
``ScriptedVendorTransport`` answers a real adapter's requests from a script. Both are
``synthetic``: their receipts can never say ``live``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

from .compute_vendor_errors import (
    ComputeVendorError,
    VendorTransportError,
    classify_http,
    classify_transport,
    malformed_response,
)
from .compute_vendor_http import (
    VendorHttpRequest,
    VendorHttpResponse,
    VendorHttpTransport,
    allowlist,
)
from .compute_vendor_money import (
    CapDecision,
    build_quote,
    cents_ceil,
    check_decision,
    parse_rate_usd,
    rate_text,
    require_launchable,
    verify_launched_rate,
)
from .compute_vendor_secrets import VendorCredential
from .compute_vendors import (
    CatalogQuery,
    CleanupResult,
    CostObservation,
    EvidenceClass,
    GpuOffer,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    OperatorLimits,
    Quote,
    StopResult,
    Termination,
    VendorManifest,
    WorkloadObservation,
    utc_text,
)


class ManualClock:
    """One hand-driven time for ``now``, ``monotonic`` and ``sleep``."""

    def __init__(self, start: datetime | None = None):
        self._start = start or datetime(2026, 1, 1, tzinfo=UTC)
        self.elapsed = 0.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds


@dataclass(frozen=True)
class ScriptedFailure:
    """One failure to inject: an HTTP status and body, or a transport error."""

    status: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b"{}"
    transport: VendorTransportError | None = None

    def respond(self) -> VendorHttpResponse:
        if self.transport is not None:
            raise VendorTransportError(self.transport.phase, self.transport.cls)
        return VendorHttpResponse(self.status or 200, self.headers, self.body)


@dataclass(frozen=True)
class RecordedRequest:
    """What is kept of a request: never the credential, a body or a header value."""

    method: str
    path: str
    query: tuple[tuple[str, str], ...]
    operation: str
    mutating: bool
    digest: str
    credential_presented: bool


Reply = VendorHttpResponse | ScriptedFailure | VendorTransportError
Responder = Callable[[VendorHttpRequest], Reply]


def json_reply(status: int, body: Any, headers: Mapping[str, str] | None = None):
    return VendorHttpResponse(
        status, {"content-type": "application/json", **(headers or {})}, json.dumps(body).encode()
    )


class ScriptedVendorTransport:
    """Answers requests from ``script``, a list of ``(method, path_regex, reply)`` consumed in
    order, and after that from ``responder`` when there is one. Anything else is a test bug."""

    evidence_class: EvidenceClass = "synthetic"

    def __init__(
        self,
        script: Iterable[tuple[str, str, Reply]] = (),
        *,
        responder: Responder | None = None,
    ):
        self._script = list(script)
        self._responder = responder
        self.requests: list[RecordedRequest] = []

    def send(self, request: VendorHttpRequest, credential: VendorCredential) -> VendorHttpResponse:
        self.requests.append(
            RecordedRequest(
                request.method,
                request.path,
                request.query,
                request.operation,
                request.mutating,
                request.digest(),
                isinstance(credential, VendorCredential),
            )
        )
        if self._script:
            method, pattern, reply = self._script.pop(0)
            if method != request.method or not re.fullmatch(pattern, request.path):
                raise AssertionError(f"unexpected request {request.method} {request.path}")
        elif self._responder is not None:
            reply = self._responder(request)
        else:
            raise AssertionError(f"unscripted request {request.method} {request.path}")
        if isinstance(reply, VendorTransportError):
            raise reply
        return reply.respond() if isinstance(reply, ScriptedFailure) else reply

    def assert_done(self) -> None:
        if self._script:
            raise AssertionError(f"{len(self._script)} scripted step(s) were not used")


@dataclass
class _Workload:
    external_id: str
    name: str
    rate: str | None
    created: datetime
    deadline: str
    env: Mapping[str, str]
    status: str = "running"
    exit_code: int | None = None
    ended: datetime | None = None


FAKE_GPU_ID = "fake-gpu-24"
FAKE_RAW_FIELDS = ("id", "name", "status", "rate", "deadline")
_FAKE_STATES = {
    "queued": "pending",
    "booting": "provisioning",
    "running": "running",
    "stopping": "stopping",
    "exited": "exited",
    "failed": "failed",
    "preempted": "interrupted",
    "deleted": "terminated",
}


class FakeComputeVendor:
    """A vendor in memory. It accepts a ``synthetic`` credential only, is not in the registry,
    and records its own calls as a transport would."""

    manifest: ClassVar[VendorManifest] = VendorManifest(
        vendor_id="fake",
        adapter_version="1",
        summary="In-memory vendor for tests; never a real provider.",
        api_origin="https://fake-vendor.test",
        settings_model=None,
        capabilities=frozenset(
            {
                "launch",
                "observe",
                "stop",
                "cleanup",
                "catalog",
                "quote",
                "idempotency_key",
                "native_deadline",
                "exit_code",
                "billed_cost",
            }
        ),
        host_trust="vendor_datacenter",
        deadline_enforcement="vendor_native",
        stop_margin_seconds=60,
    )
    evidence_class: EvidenceClass = "synthetic"

    def __init__(self, *, limits: OperatorLimits, clock: Callable[[], datetime]):
        self._limits = limits
        self._clock = clock
        self._elapsed = timedelta(0)
        self._sequence = 0
        self.workloads: dict[str, _Workload] = {}
        self.requests: list[RecordedRequest] = []
        self.hourly_rate: Any = "0.40"
        self.rate_after_create: Any = None  # None: what was quoted
        self.lose_next_create_reply = False
        self._failures: list[tuple[str, int, ScriptedFailure]] = []

    @classmethod
    def open(
        cls,
        *,
        settings: Any,
        credential: VendorCredential,
        transport: VendorHttpTransport | None,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
    ) -> FakeComputeVendor:
        if settings is not None or credential.source != "synthetic":
            raise ValueError("the fake vendor takes a synthetic credential and no settings")
        return cls(limits=limits, clock=clock)

    # -- faults ----------------------------------------------------------------------------

    def fail_next(self, target: str, failure: ScriptedFailure, *, after: int = 0) -> None:
        """Fail the next ``read``, ``create``, ``stop`` or ``delete``, after ``after`` good ones."""
        self._failures.append((target, after, failure))

    def advance(self, seconds: float) -> None:
        self._elapsed += timedelta(seconds=seconds)
        for workload in self.workloads.values():
            if workload.status == "running" and utc_text(self._now()) >= workload.deadline:
                self._end(workload, "exited", None)

    def exit(self, code: int | None, external_id: str | None = None) -> None:
        for workload in self.workloads.values():
            if external_id in (None, workload.external_id):
                self._end(workload, "exited", code)

    def set_status(self, external_id: str, status: str) -> None:
        self.workloads[external_id].status = status

    def add_duplicate(self, name: str) -> str:
        source = next(item for item in self.workloads.values() if item.name == name)
        return self._create(name, source.rate, source.deadline, source.env).external_id

    # -- plumbing --------------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock() + self._elapsed

    def _end(self, workload: _Workload, status: str, code: int | None) -> None:
        workload.status, workload.exit_code, workload.ended = status, code, self._now()

    def _create(self, name: str, rate: Any, deadline: str, env: Mapping[str, str]) -> _Workload:
        self._sequence += 1
        workload = _Workload(f"fake-{self._sequence}", name, rate, self._now(), deadline, env)
        self.workloads[workload.external_id] = workload
        return workload

    def _call(self, request: VendorHttpRequest, target: str) -> None:
        """Record one call and apply an injected failure, classified as a real one would be."""
        self.requests.append(
            RecordedRequest(
                request.method,
                request.path,
                request.query,
                request.operation,
                request.mutating,
                request.digest(),
                True,
            )
        )
        for index, (wanted, after, failure) in enumerate(self._failures):
            if wanted != target:
                continue
            if after:
                self._failures[index] = (wanted, after - 1, failure)
                return
            del self._failures[index]
            self._raise(request, failure)

    def _raise(self, request: VendorHttpRequest, failure: ScriptedFailure) -> None:
        if failure.transport is not None:
            raise classify_transport(
                "fake", request.operation, failure.transport, mutating=request.mutating
            )
        if failure.status is not None and failure.status >= 300:
            raise classify_http(
                "fake",
                request.operation,
                failure.status,
                retry_after=failure.headers.get("retry-after"),
                mutating=request.mutating,
            )
        raise malformed_response(
            "fake", request.operation, status=failure.status, mutating=request.mutating
        )

    def _read(self, operation: str, path: str) -> None:
        self._call(VendorHttpRequest("GET", path, operation=operation), "read")

    # -- the adapter -----------------------------------------------------------------------

    def check_credential(self) -> None:
        self._read("read_account", "/account")

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]:
        self._read("read_catalog", "/catalog")
        if (
            query.pricing == "spot"
            or query.tier not in (None, "vram_24")
            or query.vendor_gpu_id not in (None, FAKE_GPU_ID)
        ):
            return ()
        return (self._offer(query.gpu_count),)

    def _offer(self, count: int) -> GpuOffer:
        rate = parse_rate_usd(self.hourly_rate)
        return GpuOffer(
            vendor_id="fake",
            offer_id=FAKE_GPU_ID,
            vendor_gpu_id=FAKE_GPU_ID,
            display_name="Fake 24 GB",
            tier="vram_24",
            vram_gb=24,
            gpu_count=count,
            vcpus=8,
            memory_gb=32,
            region="FAKE-1",
            pricing="on_demand",
            availability="available",
            host_trust="vendor_datacenter",
            hourly_rate_usd=None if rate is None else rate_text(rate * count),
            rate_basis="fake_list_price",
            observed_at=utc_text(self._now()),
        )

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote:
        self._read("read_catalog", "/catalog")
        offer = self._offer(spec.profile.gpu_count)
        return build_quote(
            spec=spec,
            binding=binding,
            offer=offer,
            hourly_rate=parse_rate_usd(offer.hourly_rate_usd),
            rate_basis=offer.rate_basis,
            storage_included=True,
            limits=self._limits,
            manifest=self.manifest,
            now=self._now(),
        )

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]:
        self._read("list_workloads", "/workloads")
        return tuple(
            self._observation(item)
            for item in self.workloads.values()
            if item.name == workload_name and item.status != "deleted"
        )

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest:
        return VendorHttpRequest(
            "POST",
            "/workloads",
            json_body={
                "name": binding.workload_name,
                "image": spec.image,
                "command": list(spec.command),
                "env": dict(spec.env),
                "gpu": quote.vendor_gpu_id,
                "stop_at": binding.deadline_at,
            },
            operation="create_workload",
            mutating=True,
        )

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, decision: CapDecision
    ) -> LaunchResult:
        require_launchable("fake", spec, self._limits)
        check_decision(decision, spec, binding, quote, self._now())
        request = self.build_launch_request(spec, binding, quote)
        self._call(request, "create")
        reported = quote.hourly_rate_usd
        if self.rate_after_create is not None:
            reported = self.rate_after_create
        workload = self._create(
            binding.workload_name,
            rate_text(parse_rate_usd(reported)),
            binding.deadline_at,
            spec.env,
        )
        if self.lose_next_create_reply:
            self.lose_next_create_reply = False
            raise classify_transport(
                "fake", "create_workload", VendorTransportError("sent", "timeout"), mutating=True
            )
        try:
            verify_launched_rate(quote, reported)
        except ComputeVendorError as error:
            error.external_id = workload.external_id
            self.stop(workload.external_id)
            self.cleanup(workload.external_id)
            raise
        return LaunchResult(binding, workload.external_id, True, self._observation(workload), quote)

    def observe(self, external_id: str) -> WorkloadObservation:
        self._read("read_workload", "/workloads/one")
        workload = self.workloads.get(external_id)
        return self._absent(external_id) if workload is None else self._observation(workload)

    def _absent(self, external_id: str) -> WorkloadObservation:
        return WorkloadObservation(
            vendor_id="fake",
            external_id=external_id,
            workload_name=None,
            state="terminated",
            vendor_state="absent",
            termination=Termination("unknown"),
            cost=CostObservation(None, None, None, None, "unknown", False, False),
            started_at=None,
            observed_at=utc_text(self._now()),
            deadline_at=None,
            raw_status={},
            raw_digest=hashlib.sha256(b"").hexdigest(),
        )

    def _observation(self, workload: _Workload) -> WorkloadObservation:
        state = _FAKE_STATES.get(workload.status, "unknown")
        termination = None
        if state == "exited":
            code = workload.exit_code
            if code is not None:
                termination = Termination("completed" if code == 0 else "nonzero_exit", code)
            elif workload.ended and utc_text(workload.ended) >= workload.deadline:
                termination = Termination("deadline")
            else:
                termination = Termination("stopped")
        elif state in ("failed", "interrupted", "terminated"):
            reasons = {"failed": "vendor_failure", "interrupted": "interrupted"}
            termination = Termination(reasons.get(state, "unknown"))  # type: ignore[arg-type]
        runtime = int(((workload.ended or self._now()) - workload.created).total_seconds())
        rate = parse_rate_usd(workload.rate)
        raw = {
            "id": workload.external_id,
            "name": workload.name,
            "status": workload.status,
            "rate": workload.rate,
            "deadline": workload.deadline,
            # A vendor object echoes the environment; the allowlist must drop it.
            "env": dict(workload.env),
        }
        return WorkloadObservation(
            vendor_id="fake",
            external_id=workload.external_id,
            workload_name=workload.name,
            state=state,  # type: ignore[arg-type]
            vendor_state=workload.status if state != "unknown" else "unrecognized",
            termination=termination,
            cost=CostObservation(
                hourly_rate_usd=rate_text(rate),
                runtime_seconds=runtime,
                estimated_cents=None if rate is None else cents_ceil(rate, runtime),
                billed_cents=None,
                basis="unknown" if rate is None else "rate_times_runtime_estimate",
                final=False,
                billing_active=state in ("provisioning", "running", "stopping"),
            ),
            started_at=utc_text(workload.created),
            observed_at=utc_text(self._now()),
            deadline_at=workload.deadline,
            raw_status=allowlist(raw, FAKE_RAW_FIELDS),
            raw_digest=hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
        )

    def stop(self, external_id: str) -> StopResult:
        request = VendorHttpRequest(
            "POST", "/workloads/one/stop", operation="stop_workload", mutating=True
        )
        self._call(request, "stop")
        workload = self.workloads.get(external_id)
        if workload is None or workload.status == "deleted":
            return StopResult(external_id, "terminated", "absent")
        if workload.status in ("exited", "failed", "preempted"):
            found = self._observation(workload)
            return StopResult(external_id, found.state, "already_stopped", found)
        self._end(workload, "exited", None)
        return StopResult(external_id, "exited", "stopped", self._observation(workload))

    def cleanup(self, external_id: str) -> CleanupResult:
        request = VendorHttpRequest(
            "DELETE", "/workloads/one", operation="delete_workload", mutating=True
        )
        self._call(request, "delete")
        workload = self.workloads.get(external_id)
        if workload is None or workload.status == "deleted":
            return CleanupResult((external_id,), False, "already_absent")
        workload.status = "deleted"
        return CleanupResult((external_id,), False, "deleted")

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult:
        try:
            absent = self.observe(external_id).state == "terminated"
            unnamed = not self.find(workload_name)
        except ComputeVendorError:
            return CleanupResult((external_id,), False, "already_absent")
        return CleanupResult(
            (external_id,), absent and unnamed, "already_absent", ("read_by_id", "find_by_name")
        )

    def billed_cost(self, external_id: str, started_at: str, ended_at: str) -> CostObservation:
        self._read("read_billing", "/billing")
        workload = self.workloads.get(external_id)
        rate = None if workload is None else parse_rate_usd(workload.rate)
        if workload is None or workload.ended is None or rate is None:
            return CostObservation(None, None, None, None, "unknown", False, None)
        runtime = int((workload.ended - workload.created).total_seconds())
        cents = cents_ceil(Decimal(rate), runtime)
        return CostObservation(rate_text(rate), runtime, None, cents, "vendor_billed", True, False)
