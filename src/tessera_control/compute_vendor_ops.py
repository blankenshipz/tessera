"""The only sanctioned way to call a compute vendor adapter.

Each function writes its receipts in order and keeps two rules: nothing is created without a
recorded quote, a cap decision and a recorded intent; and a failed receipt never stops a stop
or a cleanup. Mutating calls are never retried here. Reads are, a bounded number of times.

``now`` is a callable returning an aware datetime. ``sleep``, ``clock`` (monotonic seconds) and
``jitter`` are injectable so that tests never wait.
"""

from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, TypeVar

from .compute_vendor_errors import CapExceeded, ComputeVendorError
from .compute_vendor_money import (
    SpendCaps,
    enforce_caps,
    quote_summary,
    require_launchable,
)
from .compute_vendor_receipts import ReceiptKind, ReceiptSink, VendorReceipt
from .compute_vendors import (
    WORKLOAD_NAME_PREFIX,
    CleanupResult,
    ComputeVendorAdapter,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    OperatorLimits,
    Quote,
    StopResult,
    Termination,
    WorkloadObservation,
    utc_text,
)

READ_ATTEMPTS = 3
READ_BUDGET_SECONDS = 15.0
READ_BASE_PAUSE_SECONDS = 0.5
READ_MAX_PAUSE_SECONDS = 4.0
READ_RETRY_AFTER_CAP_SECONDS = 5
# The default and the most a binding may add to the runtime: ``launch_workload`` refuses more.
PROVISIONING_ALLOWANCE_SECONDS = 900
SETTLE_SECONDS = 30
CLEANUP_CONFIRM_SECONDS = 120
CLEANUP_POLL_SECONDS = 5
MAX_SWEEPS = 5

Now = Callable[[], datetime]
Sleep = Callable[[float], None]
Clock = Callable[[], float]
T = TypeVar("T")


def read_with_retry(
    read: Callable[[], T],
    *,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    jitter: Callable[[], float] = random.random,
) -> T:
    """``read()``, repeated while it fails retryably: at most three attempts, and no new one
    starts later than 15 seconds after the first. For reads only."""
    started = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            return read()
        except ComputeVendorError as error:
            if not error.retryable or error.effect_unknown or attempt >= READ_ATTEMPTS:
                raise
            pause = min(READ_MAX_PAUSE_SECONDS, READ_BASE_PAUSE_SECONDS * 2 ** (attempt - 1))
            pause *= 0.5 + 0.5 * jitter()
            if error.retry_after_seconds is not None:
                pause = max(pause, min(error.retry_after_seconds, READ_RETRY_AFTER_CAP_SECONDS))
            if clock() - started + pause > READ_BUDGET_SECONDS:
                raise
        sleep(pause)


def launch_token(vendor_id: str, attempt_ref: str, launch_ordinal: int, spec_digest: str) -> str:
    parts = (
        "tessera.compute-vendor.launch.v1",
        vendor_id,
        attempt_ref,
        str(launch_ordinal),
        spec_digest,
    )
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


def bind_launch(
    vendor_id: str,
    attempt_ref: str,
    launch_ordinal: int,
    spec: LaunchSpec,
    *,
    now: datetime,
    provisioning_allowance_seconds: int = PROVISIONING_ALLOWANCE_SECONDS,
) -> LaunchBinding:
    """The launch's name and absolute deadline. Keep it and replay it unchanged on a retry: a
    vendor's idempotency key only matches the same body, and the deadline is in the body."""
    if type(provisioning_allowance_seconds) is not int or not (
        0 <= provisioning_allowance_seconds <= PROVISIONING_ALLOWANCE_SECONDS
    ):
        raise ValueError(
            f"provisioning_allowance_seconds must be 0 to {PROVISIONING_ALLOWANCE_SECONDS}"
        )
    token = launch_token(vendor_id, attempt_ref, launch_ordinal, spec.digest)
    deadline = now + timedelta(seconds=provisioning_allowance_seconds + spec.max_runtime_seconds)
    return LaunchBinding(
        vendor_id=vendor_id,
        attempt_ref=attempt_ref,
        launch_ordinal=launch_ordinal,
        token=token,
        workload_name=WORKLOAD_NAME_PREFIX + token,
        spec_digest=spec.digest,
        bound_at=utc_text(now),
        deadline_at=utc_text(deadline),
    )


def deadline_passed(binding: LaunchBinding, now: datetime) -> bool:
    return now >= binding.deadline


class _Recorder:
    """Builds and appends the receipts of one operation on one binding."""

    def __init__(
        self,
        adapter: ComputeVendorAdapter,
        binding: LaunchBinding,
        sink: ReceiptSink,
        now: Now,
    ):
        if adapter.manifest.vendor_id != binding.vendor_id:
            raise ValueError("the binding is for another vendor")
        self._adapter = adapter
        self._binding = binding
        self._sink = sink
        self._now = now
        self._started = utc_text(now())
        self._failure: Exception | None = None

    def write(self, kind: ReceiptKind, **fields: Any) -> str:
        manifest = self._adapter.manifest
        fields.setdefault("evidence_class", self._adapter.evidence_class)
        return self._sink.append(
            VendorReceipt(
                kind=kind,
                vendor_id=manifest.vendor_id,
                adapter_version=manifest.adapter_version,
                manifest_digest=manifest.digest,
                token=self._binding.token,
                attempt_ref=self._binding.attempt_ref,
                spec_digest=self._binding.spec_digest,
                started_at=self._started,
                finished_at=utc_text(self._now()),
                previous_digest=self._sink.last_digest(self._binding.token),
                **fields,
            )
        )

    def write_later(self, kind: ReceiptKind, **fields: Any) -> None:
        """For a reduce-only operation: a failure is kept until ``finish``, so that a full disk
        cannot leave a workload running."""
        try:
            self.write(kind, **fields)
        except Exception as error:  # noqa: BLE001 - raised by finish()
            self._failure = self._failure or error

    def finish(self) -> None:
        if self._failure is not None:
            raise self._failure

    def failure(self, error: ComputeVendorError, **fields: Any) -> None:
        """Record a refusal or failure. The caller raises ``error`` itself, so a sink that also
        fails must not replace it."""
        with suppress(Exception):
            self.write(
                "cap_refusal" if isinstance(error, CapExceeded) else "error",
                error=error.to_json(),
                external_id=error.external_id,
                **fields,
            )


def _observation_json(observation: WorkloadObservation) -> dict[str, Any]:
    return observation.to_json()


def _select(
    vendor_id: str, operation: str, found: tuple[WorkloadObservation, ...]
) -> WorkloadObservation | None:
    """The one workload of that name. A deleted one counts only when nothing else is there."""
    present = [item for item in found if item.state != "terminated"]
    if len(present) > 1:
        raise ComputeVendorError(
            "vendor_internal",
            "duplicate_workloads",
            vendor_id=vendor_id,
            operation=operation,
            retryable=False,
        )
    if present:
        return present[0]
    return found[0] if found else None


def launch_workload(
    adapter: ComputeVendorAdapter,
    spec: LaunchSpec,
    binding: LaunchBinding,
    caps: SpendCaps | None,
    limits: OperatorLimits,
    sink: ReceiptSink,
    *,
    now: Now,
    dry_run: bool = False,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    jitter: Callable[[], float] = random.random,
    known_external_id: str | None = None,
) -> LaunchResult | Quote:
    """Launch at most one workload for ``binding``, or with ``dry_run`` return the quote of the
    launch that would have been made.

    A workload already carrying the binding's name is returned with ``created`` False. Some
    vendors no longer list one that has ended: a caller that recorded the id of an earlier launch
    of this binding passes it as ``known_external_id``. That workload is then returned, or the
    launch is refused when the vendor has forgotten it; no second one is ever started. After an
    error with ``effect_unknown``, call ``reconcile_launch`` before calling this again. If the
    final ``launch`` receipt cannot be written the sink's error is raised and the workload is
    running: the recorded intent and the binding are enough to find it."""
    recorder = _Recorder(adapter, binding, sink, now)
    vendor_id = adapter.manifest.vendor_id
    retry = {"sleep": sleep, "clock": clock, "jitter": jitter}
    quoted: dict[str, Any] = {}
    try:
        _check_binding(vendor_id, spec, binding)
        require_launchable(vendor_id, spec, limits)
        existing = _select(
            vendor_id,
            "launch",
            read_with_retry(lambda: adapter.find(binding.workload_name), **retry),
        )
        if existing is None and known_external_id is not None:
            existing = _known(adapter, binding, known_external_id, retry)
        if existing is None and deadline_passed(binding, now()):
            raise ComputeVendorError(
                "invalid_request", "binding_expired", vendor_id=vendor_id, operation="launch"
            )
        quote = None
        if existing is None:
            quote = read_with_retry(lambda: adapter.quote(spec, binding), **retry)
            quoted = {"quote": quote_summary(quote)}
    except ComputeVendorError as error:
        recorder.failure(error)
        raise
    if existing is not None:
        existing = _with_deadline(adapter, binding, existing, now())
        recorder.write(
            "observe",
            external_id=existing.external_id,
            observation=_observation_json(existing),
        )
        return LaunchResult(binding, existing.external_id, False, existing, None)
    assert quote is not None
    recorder.write("quote", **quoted)
    try:
        moment = now()
        decision = enforce_caps(
            quote,
            caps,
            limits,
            spec,
            moment,
            stop_margin_seconds=adapter.manifest.stop_margin_seconds,
        )
        _check_window(vendor_id, binding, limits, moment)
        request_digest = adapter.build_launch_request(spec, binding, quote).digest()
    except ComputeVendorError as error:
        recorder.failure(error, **quoted)
        raise
    planned = {
        **quoted,
        "request_digest": request_digest,
        "decision_digest": decision.digest,
    }
    if dry_run:
        recorder.write("launch_plan", evidence_class="dry_run", **planned)
        return quote
    recorder.write("launch_intent", **planned)  # no record, no launch
    try:
        result = adapter.launch(spec, binding, quote, decision)
    except ComputeVendorError as error:
        recorder.failure(error, **planned)
        raise
    if not result.created:  # the adapter knew of an earlier one and sent no create
        found = _with_deadline(adapter, binding, result.observation, now())
        recorder.write(
            "observe", external_id=result.external_id, observation=_observation_json(found)
        )
        return replace(result, observation=found)
    recorder.write(
        "launch",
        external_id=result.external_id,
        observation=_observation_json(result.observation),
        **planned,
    )
    return result


def _known(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    external_id: str,
    retry: dict[str, Any],
) -> WorkloadObservation:
    """The workload an earlier launch of this binding is known to have created."""
    found = read_with_retry(lambda: adapter.observe(external_id), **retry)
    code = None
    if found.vendor_state == "absent":
        code = "workload_already_ended"
    elif found.workload_name != binding.workload_name:
        code = "binding_mismatch"
    if code is not None:
        raise ComputeVendorError(
            "invalid_request",
            code,
            vendor_id=adapter.manifest.vendor_id,
            operation="launch",
            external_id=external_id,
        )
    return found


def _check_binding(vendor_id: str, spec: LaunchSpec, binding: LaunchBinding) -> None:
    expected = launch_token(vendor_id, binding.attempt_ref, binding.launch_ordinal, spec.digest)
    if binding.spec_digest != spec.digest or binding.token != expected:
        raise ComputeVendorError(
            "invalid_request", "binding_mismatch", vendor_id=vendor_id, operation="launch"
        )


def _check_window(
    vendor_id: str, binding: LaunchBinding, limits: OperatorLimits, now: datetime
) -> None:
    """The binding comes from the caller, so its deadline is held to the operator's runtime
    ceiling too, with the standard time to provision on top."""
    longest = limits.max_runtime_seconds + PROVISIONING_ALLOWANCE_SECONDS
    if binding.deadline > now + timedelta(seconds=longest):
        raise CapExceeded("runtime_cap_exceeded", vendor_id=vendor_id, operation="launch")


def _with_deadline(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    observation: WorkloadObservation,
    now: datetime,
) -> WorkloadObservation:
    """A vendor that enforces the deadline may clear it when it stops the workload, so only the
    binding can tell a deadline stop from another one."""
    if (
        "native_deadline" in adapter.manifest.capabilities
        and observation.state == "exited"
        and observation.termination == Termination("stopped")
        and deadline_passed(binding, now)
    ):
        return replace(observation, termination=Termination("deadline"))
    return observation


def observe_workload(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    external_id: str,
    sink: ReceiptSink,
    *,
    now: Now,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    jitter: Callable[[], float] = random.random,
) -> WorkloadObservation:
    recorder = _Recorder(adapter, binding, sink, now)
    try:
        found = read_with_retry(
            lambda: adapter.observe(external_id), sleep=sleep, clock=clock, jitter=jitter
        )
    except ComputeVendorError as error:
        recorder.failure(error)
        raise
    found = _with_deadline(adapter, binding, found, now())
    recorder.write("observe", external_id=external_id, observation=_observation_json(found))
    return found


def stop_workload(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    external_id: str,
    sink: ReceiptSink,
    *,
    now: Now,
) -> StopResult:
    recorder = _Recorder(adapter, binding, sink, now)
    result = _stop(adapter, recorder, external_id)
    recorder.finish()
    return result


def _stop(adapter: ComputeVendorAdapter, recorder: _Recorder, external_id: str) -> StopResult:
    try:
        result = adapter.stop(external_id)
    except ComputeVendorError as error:
        error.external_id = error.external_id or external_id
        recorder.failure(error)
        raise
    recorder.write_later("stop", external_id=external_id, observation=result.to_json())
    return result


def _delete(adapter: ComputeVendorAdapter, recorder: _Recorder, external_id: str) -> CleanupResult:
    """Stop, then delete. A stop that fails does not prevent the delete, which also ends
    compute billing."""
    with suppress(ComputeVendorError):  # recorded by _stop
        _stop(adapter, recorder, external_id)
    try:
        return adapter.cleanup(external_id)
    except ComputeVendorError as error:
        error.external_id = error.external_id or external_id
        recorder.failure(error)
        raise


def cleanup_workload(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    external_id: str,
    sink: ReceiptSink,
    *,
    now: Now,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> CleanupResult:
    """Stop, delete, then prove absence, polling for up to two minutes. ``settled`` False means
    absence was not proved: the workload may still exist and cost money.

    When the vendor did not know the workload it was told to delete, one created a moment ago may
    only not be visible yet: absence must then be proved twice, ``SETTLE_SECONDS`` apart."""
    recorder = _Recorder(adapter, binding, sink, now)
    deleted = _delete(adapter, recorder, external_id)
    started = clock()
    proved_since: float | None = None
    settle_seconds = SETTLE_SECONDS if deleted.basis == "already_absent" else 0
    while True:
        proof = adapter.confirm_settled(external_id, binding.workload_name)
        moment = clock()
        if not proof.settled:
            proved_since = None
        elif proved_since is None:
            proved_since = moment
        if proved_since is not None and moment - proved_since >= settle_seconds:
            break
        if moment - started + CLEANUP_POLL_SECONDS > CLEANUP_CONFIRM_SECONDS:
            proof = replace(proof, settled=False)
            break
        sleep(CLEANUP_POLL_SECONDS)
    result = CleanupResult((external_id,), proof.settled, deleted.basis, proof.reads)
    recorder.write_later("cleanup", external_id=external_id, observation=result.to_json())
    recorder.finish()
    return result


def enforce_deadline_watchdog(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    external_id: str,
    sink: ReceiptSink,
    *,
    now: Now,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> CleanupResult | None:
    """One tick of a caller's watchdog: None before the binding's deadline, and from then on a
    whole ``cleanup_workload``. A stop is not enough where the vendor does not enforce the
    deadline: a stopped Vast.ai instance still pays for its disk, and a Lambda Cloud machine
    bills until it is terminated. Call it again until the result is ``settled``."""
    if not deadline_passed(binding, now()):
        return None
    return cleanup_workload(adapter, binding, external_id, sink, now=now, sleep=sleep, clock=clock)


def _present(
    adapter: ComputeVendorAdapter, binding: LaunchBinding, retry: dict[str, Any]
) -> list[WorkloadObservation]:
    found = read_with_retry(lambda: adapter.find(binding.workload_name), **retry)
    return [item for item in found if item.state != "terminated"]


def _pause(seconds: float, sleep: Sleep, clock: Clock) -> None:
    """At least ``seconds``, even when a sleep returns early."""
    until = clock() + seconds
    while (left := until - clock()) > 0:
        sleep(max(left, 0.01))  # a remainder too small to move the clock would never end


def cleanup_by_token(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    sink: ReceiptSink,
    *,
    now: Now,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    settle_seconds: float = SETTLE_SECONDS,
) -> CleanupResult:
    """Delete every workload that carries the binding's name, including a duplicate from an
    ambiguous create. Settled after two empty reads ``settle_seconds`` apart."""
    recorder = _Recorder(adapter, binding, sink, now)
    retry = {"sleep": sleep, "clock": clock}
    deleted: list[str] = []
    empty = 0
    for _ in range(MAX_SWEEPS):
        try:
            present = _present(adapter, binding, retry)
        except ComputeVendorError as error:
            recorder.failure(error)
            raise
        empty = 0 if present else empty + 1
        if empty == 2:
            break
        failure = None
        for item in present:
            # One that cannot be deleted must not shield the others.
            try:
                _delete(adapter, recorder, item.external_id)
            except ComputeVendorError as error:
                failure = failure or error
            else:
                if item.external_id not in deleted:
                    deleted.append(item.external_id)
        if failure is not None:
            raise failure
        _pause(settle_seconds, sleep, clock)
    result = CleanupResult(
        tuple(deleted),
        empty == 2,
        "deleted" if deleted else "never_created",
        ("find_by_name",) * empty,
    )
    recorder.write_later("cleanup", observation=result.to_json())
    recorder.finish()
    return result


def reconcile_launch(
    adapter: ComputeVendorAdapter,
    binding: LaunchBinding,
    sink: ReceiptSink,
    *,
    now: Now,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    settle_seconds: float = SETTLE_SECONDS,
) -> WorkloadObservation | None:
    """What an ambiguous launch left. None only after two empty reads ``settle_seconds`` apart;
    only then may the same binding be launched again."""
    recorder = _Recorder(adapter, binding, sink, now)
    retry = {"sleep": sleep, "clock": clock}
    vendor_id = adapter.manifest.vendor_id
    found = None
    try:
        for attempt in range(2):
            if attempt:
                _pause(settle_seconds, sleep, clock)
            matches = read_with_retry(lambda: adapter.find(binding.workload_name), **retry)
            found = _select(vendor_id, "reconcile", matches)
            if found is not None:
                break
    except ComputeVendorError as error:
        recorder.failure(error)
        raise
    if found is None:
        recorder.write("observe", observation={"state": "absent", "reads": ["find_by_name"] * 2})
        return None
    found = _with_deadline(adapter, binding, found, now())
    recorder.write("observe", external_id=found.external_id, observation=_observation_json(found))
    return found


__all__ = [
    "bind_launch",
    "cleanup_by_token",
    "cleanup_workload",
    "deadline_passed",
    "enforce_deadline_watchdog",
    "launch_workload",
    "observe_workload",
    "read_with_retry",
    "reconcile_launch",
    "stop_workload",
]
