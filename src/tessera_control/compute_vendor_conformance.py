"""The conformance contract every compute vendor adapter must pass, as importable checks.

``CHECKS`` holds 28 functions. Each takes a ``VendorHarness``, asks it for a fresh ``world``
(an open adapter over a synthetic vendor that the harness can steer) and raises
``ConformanceFailure`` when the adapter breaks the contract. A check of something the manifest
does not claim asserts the documented refusal instead of skipping.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import replace
from fractions import Fraction
from typing import Any, Protocol

from .compute_vendor_errors import CapExceeded, ComputeVendorError, VendorTransportError
from .compute_vendor_fixture import ManualClock, RecordedRequest, ScriptedFailure
from .compute_vendor_money import SpendCaps, cents_ceil, enforce_caps, parse_rate_usd
from .compute_vendor_ops import (
    READ_ATTEMPTS,
    READ_BUDGET_SECONDS,
    bind_launch,
    cleanup_by_token,
    cleanup_workload,
    launch_workload,
    observe_workload,
    reconcile_launch,
    stop_workload,
)
from .compute_vendor_receipts import MemoryReceiptSink, verify_chain
from .compute_vendors import (
    REQUIRED_CAPABILITIES,
    CatalogQuery,
    ComputeVendorAdapter,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    LifecycleState,
    OperatorLimits,
    Quote,
    VendorManifest,
    validate_adapter_class,
)

AMPLE_CENTS = 1_000_000


class ConformanceFailure(AssertionError):  # noqa: N818 - reads as the verdict it is
    pass


class VendorWorld(Protocol):
    """One fresh synthetic vendor with an adapter open on it."""

    adapter: ComputeVendorAdapter
    limits: OperatorLimits
    sink: MemoryReceiptSink
    clock: ManualClock
    credential_value: str
    raw_fields: frozenset[str]  # what ``raw_status`` may hold
    absent_id: str  # a well-formed id of no workload

    @property
    def requests(self) -> list[RecordedRequest]: ...

    def spec(self, **changes: Any) -> LaunchSpec: ...

    def set_rate(self, rate: Any) -> None: ...  # what the catalog lists, per hour

    def set_launched_rate(self, rate: Any) -> None: ...  # what a new workload reports

    def lose_next_create_reply(self) -> None: ...  # created, but the reply never arrives

    def fail_next(
        self, target: str, failure: ScriptedFailure, *, after: int = 0, times: int = 1
    ) -> None: ...  # target: read, create, stop or delete

    def add_duplicate(self, workload_name: str) -> str: ...

    def set_state(self, external_id: str, label: str) -> None: ...

    def set_exit(self, external_id: str, code: int | None) -> None: ...


class VendorHarness(Protocol):
    vendor_id: str
    # Every vendor state worth scripting (the harness's own labels) and what it must map to.
    lifecycle: Mapping[str, LifecycleState]

    def world(self, **limits: Any) -> VendorWorld: ...


# -- helpers -----------------------------------------------------------------------------------


def require(condition: Any, text: str) -> None:
    if not condition:
        raise ConformanceFailure(text)


def _bind(world: VendorWorld, spec: LaunchSpec, ref: str = "attempt-1") -> LaunchBinding:
    return bind_launch(world.adapter.manifest.vendor_id, ref, 0, spec, now=world.clock.now())


def _caps(cents: int = AMPLE_CENTS) -> SpendCaps:
    return SpendCaps(per_launch_cents=cents, remaining_budget_cents=cents)


def _launch(
    world: VendorWorld,
    spec: LaunchSpec | None = None,
    binding: LaunchBinding | None = None,
    caps: SpendCaps | None = None,
    **options: Any,
) -> Any:
    spec = spec or world.spec()
    return launch_workload(
        world.adapter,
        spec,
        binding or _bind(world, spec),
        caps or _caps(),
        world.limits,
        world.sink,
        now=world.clock.now,
        sleep=world.clock.sleep,
        clock=world.clock.monotonic,
        jitter=lambda: 0.5,
        **options,
    )


def _timing(world: VendorWorld) -> dict[str, Any]:
    clock = world.clock
    return {"now": clock.now, "sleep": clock.sleep, "clock": clock.monotonic}


def _mutating(world: VendorWorld) -> list[RecordedRequest]:
    return [request for request in world.requests if request.mutating]


def _refused(call: Callable[[], Any], kind: str, code: str | None = None) -> ComputeVendorError:
    try:
        call()
    except ComputeVendorError as error:
        require(error.kind == kind, f"expected {kind}, got {error.kind} {error.code}")
        require(code is None or error.code == code, f"expected {code}, got {error.code}")
        return error
    raise ConformanceFailure(f"expected a {kind} {code or ''} refusal")


def _kinds(world: VendorWorld) -> list[str]:
    return [receipt.kind for receipt in world.sink.receipts]


# -- the checks --------------------------------------------------------------------------------


def c01_manifest(harness: VendorHarness) -> None:
    adapter = harness.world().adapter
    manifest = adapter.manifest
    require(isinstance(manifest, VendorManifest), "manifest type")
    require(manifest.vendor_id == harness.vendor_id, "vendor id")
    require(REQUIRED_CAPABILITIES <= manifest.capabilities, "required capabilities")
    require(manifest.api_origin.startswith("https://"), "https origin")
    require(manifest.digest == replace(manifest).digest, "stable digest")
    require(validate_adapter_class(type(adapter)) is type(adapter), "adapter shape")
    adapter.check_credential()


def c02_catalog_rows(harness: VendorHarness) -> None:
    offers = harness.world().adapter.catalog(CatalogQuery(tier="vram_24"))
    require(offers, "catalog returned nothing")
    for offer in offers:
        require(offer.tier == "vram_24", "tier filter")
        rate = offer.hourly_rate_usd
        require(rate is None or parse_rate_usd(rate) is not None, "rate is a decimal string")
        require(
            not any(isinstance(value, float) for value in offer.to_json().values()),
            "a float in an offer",
        )


def c03_quote_rounds_up(harness: VendorHarness) -> None:
    world = harness.world()
    world.set_rate("0.333")
    spec = world.spec()
    quote = world.adapter.quote(spec, _bind(world, spec))
    exact = Fraction(quote.hourly_rate_usd or "0") * 100 * quote.billed_seconds_bound / 3600
    require(quote.compute_cents == math.ceil(exact), "compute cents are not rounded up")
    require(
        quote.max_exposure_cents
        == (quote.compute_cents or 0) + (quote.storage_cents or 0) + world.limits.reserve_cents,
        "exposure is not compute plus storage plus reserve",
    )
    margin = world.adapter.manifest.stop_margin_seconds
    require(quote.billed_seconds_bound >= spec.max_runtime_seconds + margin, "seconds bound")


def c04_unknown_rate(harness: VendorHarness) -> None:
    world = harness.world()
    world.set_rate("call us")
    spec = world.spec()
    quote = world.adapter.quote(spec, _bind(world, spec))
    require(quote.hourly_rate_usd is None, "an unreadable rate must be unknown")
    require(quote.max_exposure_cents is None, "exposure of an unknown rate")
    _refused(lambda: _launch(world, spec), "cap_exceeded", "rate_unknown")
    require(not _mutating(world), "a mutating request followed an unknown rate")


def c05_each_cap(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    quote = world.adapter.quote(spec, _bind(world, spec))
    cost = quote.max_exposure_cents or 0
    hourly = cents_ceil(parse_rate_usd(quote.hourly_rate_usd), 3600)  # type: ignore[arg-type]
    limits, now = world.limits, world.clock.now()

    def gate(caps: SpendCaps, **changed: Any) -> None:
        enforce_caps(quote, caps, limits.model_copy(update=changed), spec, now)

    ample, arm = _caps(), {"arm_committed_cents": 7}
    cases: list[tuple[str, Callable[[int], None]]] = [
        ("per_launch_cap_exceeded", lambda d: gate(replace(ample, per_launch_cents=cost - d))),
        (
            "per_arm_cap_exceeded",
            lambda d: gate(replace(ample, per_arm_cents=cost + 7 - d, **arm)),
        ),
        (
            "remaining_budget_exceeded",
            lambda d: gate(replace(ample, remaining_budget_cents=cost - d)),
        ),
        ("operator_launch_cap_exceeded", lambda d: gate(ample, max_launch_cents=cost - d)),
        ("hourly_rate_cap_exceeded", lambda d: gate(ample, max_hourly_rate_cents=hourly - d)),
        (
            "runtime_cap_exceeded",
            lambda d: gate(ample, max_runtime_seconds=spec.max_runtime_seconds - d),
        ),
    ]
    for code, attempt in cases:
        attempt(0)
        _refused(lambda attempt=attempt: attempt(1), "cap_exceeded", code)
    _refused(
        lambda: _launch(world, spec, caps=_caps(cost - 1)),
        "cap_exceeded",
        "per_launch_cap_exceeded",
    )
    require(not _mutating(world), "a refused launch sent a mutating request")
    require(_kinds(world) == ["quote", "cap_refusal"], "a refusal is recorded")


def c06_no_decision_no_launch(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    quote = world.adapter.quote(spec, binding)
    decision = enforce_caps(quote, _caps(), world.limits, spec, world.clock.now())
    other = world.spec(command=("echo", "other"))
    adapter = world.adapter
    _refused(lambda: adapter.launch(spec, binding, quote, None), "cap_exceeded")  # type: ignore[arg-type]
    _refused(lambda: adapter.launch(other, _bind(world, other), quote, decision), "cap_exceeded")
    raised = replace(quote, max_exposure_cents=(quote.max_exposure_cents or 0) + 1)
    _refused(lambda: adapter.launch(spec, binding, raised, decision), "cap_exceeded")
    world.clock.advance(quote.valid_seconds + 1)
    _refused(lambda: adapter.launch(spec, binding, quote, decision), "cap_exceeded", "quote_stale")
    require(not _mutating(world), "an undecided launch sent a mutating request")


def c07_launch_writes_receipts(harness: VendorHarness) -> None:
    world = harness.world()
    result = _launch(world)
    require(isinstance(result, LaunchResult) and result.created, "created")
    require(result.external_id, "external id")
    require(_kinds(world) == ["quote", "launch_intent", "launch"], "receipt order")
    require(world.sink.receipts[-1].external_id == result.external_id, "receipt external id")
    require(len(_mutating(world)) == 1, "exactly one mutating request")


def c08_launch_is_idempotent(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    first = _launch(world, spec, binding)
    before = len(_mutating(world))
    again = _launch(world, spec, binding)
    require(again.external_id == first.external_id, "another workload")
    require(again.created is False, "created twice")
    require(len(_mutating(world)) == before, "a second create was sent")


def c09_lost_create_reply(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    world.lose_next_create_reply()
    error = _refused(lambda: _launch(world, spec, binding), "transient_transport")
    require(error.effect_unknown, "a lost create reply is an unknown effect")
    before = len(_mutating(world))
    found = reconcile_launch(world.adapter, binding, world.sink, **_timing(world))
    require(found is not None, "the workload was not found")
    again = _launch(world, spec, binding)
    require(found is not None and again.external_id == found.external_id, "another workload")
    require(len(_mutating(world)) == before == 1, "a second create was sent")


def c10_failed_lookup_creates_nothing(harness: VendorHarness) -> None:
    world = harness.world()
    world.fail_next("read", ScriptedFailure(401))
    _refused(lambda: _launch(world), "auth", "credential_rejected")
    require(not _mutating(world), "created although the lookup failed")
    require(_kinds(world) == ["error"], "the failure is recorded")


def c11_rate_above_quote(harness: VendorHarness) -> None:
    for reported in ("9.99", None):
        world = harness.world()
        spec = world.spec()
        binding = _bind(world, spec)
        world.set_launched_rate(reported)
        error = _refused(
            lambda world=world, spec=spec, binding=binding: _launch(world, spec, binding),
            "cap_exceeded",
            "launched_rate_above_quote",
        )
        require(error.external_id, "the removed workload is named")
        require(not error.effect_unknown, "the workload was removed")
        require(not world.adapter.find(binding.workload_name), "the workload is still there")
        require(world.sink.receipts[-1].external_id == error.external_id, "receipt names it")


def c12_no_intent_no_launch(harness: VendorHarness) -> None:
    world = harness.world()

    class Full(MemoryReceiptSink):
        def append(self, receipt):
            if receipt.kind == "launch_intent":
                raise OSError("no space")
            return super().append(receipt)

    world.sink = Full()
    try:
        _launch(world)
    except OSError:
        pass
    else:
        raise ConformanceFailure("launched without a recorded intent")
    require(not _mutating(world), "a create was sent without a recorded intent")


def c13_dry_run(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    quote = _launch(world, spec, binding, dry_run=True)
    require(isinstance(quote, Quote), "a dry run returns the quote")
    require(not _mutating(world), "a dry run sent a mutating request")
    plan = world.sink.receipts[-1]
    require(plan.kind == "launch_plan" and plan.evidence_class == "dry_run", "launch plan")
    built = world.adapter.build_launch_request(spec, binding, quote)
    require(plan.request_digest == built.digest(), "the plan digests the exact create request")


def c14_lifecycle(harness: VendorHarness) -> None:
    world = harness.world()
    external_id = _launch(world).external_id
    require("unknown" in harness.lifecycle.values(), "an unrecognized state must be scripted")
    for label, expected in harness.lifecycle.items():
        world.set_state(external_id, label)
        state = world.adapter.observe(external_id).state
        require(state == expected, f"{label} read as {state}, not {expected}")
    require(world.adapter.observe(world.absent_id).state == "terminated", "an absent workload")


def c15_exit_codes(harness: VendorHarness) -> None:
    reports = "exit_code" in harness.world().adapter.manifest.capabilities
    if "exited" not in harness.lifecycle.values():
        # A vendor of machines cannot see the container end: it must not say that it did.
        require(not reports, "exit codes without an exited state")
        for code in (0, 3, None):
            world = harness.world()
            external_id = _launch(world).external_id
            world.set_exit(external_id, code)
            found = world.adapter.observe(external_id)
            require(found.state != "exited", "an exit the vendor cannot report")
            require(
                found.termination is None
                or (
                    found.termination.exit_code is None and found.termination.reason != "completed"
                ),
                "an exit code nobody reported",
            )
        return
    for code, reason in ((0, "completed"), (3, "nonzero_exit"), (None, "stopped")):
        world = harness.world()
        external_id = _launch(world).external_id
        world.set_exit(external_id, code)
        found = world.adapter.observe(external_id)
        require(found.state == "exited" and found.termination is not None, "exited")
        assert found.termination is not None
        if reports:
            require(found.termination.exit_code == code, "exit code")
            require(found.termination.reason == reason, "termination reason")
        else:
            require(found.termination.exit_code is None, "an exit code nobody reported")
            require(found.termination.reason == "unknown", "an exit without a code is unknown")


def c16_cost_is_an_estimate(harness: VendorHarness) -> None:
    world = harness.world()
    external_id = _launch(world).external_id
    world.clock.advance(601)
    cost = world.adapter.observe(external_id).cost
    require(cost.hourly_rate_usd is not None and cost.runtime_seconds, "rate and runtime")
    rate = Fraction(cost.hourly_rate_usd or "0")
    exact = rate * 100 * (cost.runtime_seconds or 0) / 3600
    require(cost.estimated_cents == math.ceil(exact), "estimate is not ceil(rate x runtime)")
    require(cost.basis == "rate_times_runtime_estimate", "basis")
    require(cost.final is False and cost.billed_cents is None, "an estimate is not a bill")


def c17_stop_is_idempotent(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    external_id = _launch(world, spec, binding).external_id
    for wanted, basis in (
        (external_id, "stopped"),
        (external_id, "already_stopped"),
        (world.absent_id, "absent"),
    ):
        result = stop_workload(world.adapter, binding, wanted, world.sink, now=world.clock.now)
        require(result.basis == basis, f"stop said {result.basis}, not {basis}")


def c18_cleanup_and_settlement(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    external_id = _launch(world, spec, binding).external_id
    adapter = world.adapter
    require(
        not adapter.confirm_settled(external_id, binding.workload_name).settled,
        "a running workload is not settled",
    )
    for basis in ("deleted", "already_absent"):
        result = cleanup_workload(adapter, binding, external_id, world.sink, **_timing(world))
        require(result.basis == basis, f"cleanup said {result.basis}, not {basis}")
        require(result.settled and len(result.reads) == 2, "settled by two reads")
    for failing in (0, 1):
        world.fail_next("read", ScriptedFailure(500), after=failing)
        proof = adapter.confirm_settled(external_id, binding.workload_name)
        require(not proof.settled, f"settled although read {failing + 1} failed")


def c19_cleanup_by_token(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    first = _launch(world, spec, binding).external_id
    second = world.add_duplicate(binding.workload_name)
    _refused(lambda: _launch(world, spec, binding), "vendor_internal", "duplicate_workloads")
    result = cleanup_by_token(world.adapter, binding, world.sink, **_timing(world))
    require(set(result.external_ids) == {first, second}, "not every workload was deleted")
    require(result.settled, "not settled")
    require(not world.adapter.find(binding.workload_name), "a workload is left")
    again = cleanup_by_token(world.adapter, binding, world.sink, **_timing(world))
    require(again.settled and again.basis == "never_created", "nothing left to delete")


def c20_error_mapping(harness: VendorHarness) -> None:
    timeout = VendorTransportError("sent", "timeout")
    refused = VendorTransportError("not_sent", "connect")
    tls = VendorTransportError("not_sent", "tls")
    # failure, kind, code, retryable, retry_after
    reads = [
        (ScriptedFailure(401), "auth", "credential_rejected", False, None),
        (ScriptedFailure(403), "auth", "forbidden", False, None),
        (ScriptedFailure(404), "not_found", "not_found", False, None),
        (ScriptedFailure(429), "rate_limit", "rate_limited", True, None),
        (ScriptedFailure(429, {"retry-after": "7"}), "rate_limit", "rate_limited", True, 7),
        (ScriptedFailure(500), "vendor_internal", "server_error", True, None),
        (ScriptedFailure(302), "vendor_internal", "unexpected_status", False, None),
        (
            ScriptedFailure(200, body=b"<html>"),
            "vendor_internal",
            "malformed_response",
            False,
            None,
        ),
        (ScriptedFailure(transport=timeout), "transient_transport", "timeout_sent", True, None),
        (
            ScriptedFailure(transport=refused),
            "transient_transport",
            "connect_not_sent",
            True,
            None,
        ),
        (ScriptedFailure(transport=tls), "transient_transport", "tls_verify_failed", False, None),
    ]
    world = harness.world()
    for failure, kind, code, retryable, retry_after in reads:
        world.fail_next("read", failure)
        error = _refused(world.adapter.check_credential, kind, code)
        require(error.retryable is retryable, f"{code} retryable")
        require(error.retry_after_seconds == retry_after, f"{code} retry-after")
        require(not error.effect_unknown, f"{code}: a read has no effect")
    creates = [
        (ScriptedFailure(401), "auth", False),
        (ScriptedFailure(429), "rate_limit", False),
        (ScriptedFailure(500), "vendor_internal", True),
        (ScriptedFailure(201, body=b"<html>"), "vendor_internal", True),
        (ScriptedFailure(transport=timeout), "transient_transport", True),
        (ScriptedFailure(transport=refused), "transient_transport", False),
    ]
    for failure, kind, unknown in creates:
        world = harness.world()
        if failure.status == 201 and "idempotency_key" not in world.adapter.manifest.capabilities:
            failure = replace(failure, status=200)
        world.fail_next("create", failure)
        error = _refused(lambda world=world: _launch(world), kind)
        require(error.effect_unknown is unknown, f"create {kind} effect_unknown")


def c21_retries(harness: VendorHarness) -> None:
    world = harness.world()
    world.fail_next("read", ScriptedFailure(500), times=20)
    _refused(lambda: _launch(world), "vendor_internal", "server_error")
    require(len(world.requests) == READ_ATTEMPTS, "a read is tried three times")
    require(sum(world.clock.sleeps) <= READ_BUDGET_SECONDS, "the retry budget")
    for target, failure in (
        ("create", ScriptedFailure(500)),
        ("create", ScriptedFailure(429, {"retry-after": "1"})),
    ):
        world = harness.world()
        world.fail_next(target, failure, times=20)
        _refused(lambda world=world: _launch(world), failure_kind(failure))
        require(len(_mutating(world)) == 1, "a create was retried")
    for target in ("stop", "delete"):
        world = harness.world()
        spec = world.spec()
        binding = _bind(world, spec)
        external_id = _launch(world, spec, binding).external_id
        before = len(_mutating(world))
        world.fail_next(target, ScriptedFailure(500), times=20)
        call = world.adapter.stop if target == "stop" else world.adapter.cleanup
        _refused(lambda call=call, one=external_id: call(one), "vendor_internal")
        require(len(_mutating(world)) == before + 1, f"a {target} was retried")


def failure_kind(failure: ScriptedFailure) -> str:
    return "rate_limit" if failure.status == 429 else "vendor_internal"


def c22_secret_hygiene(harness: VendorHarness) -> None:
    marker = "env-marker-4711"
    seen: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())
            seen.append(str(record.exc_info))

    def note(value: Any) -> None:
        seen.extend((repr(value), str(value)))

    def note_error(error: BaseException | None) -> None:
        while error is not None:
            note(error)
            seen.append(repr(error.args) + repr(vars(error)))
            error = error.__cause__ or error.__context__

    root, handler = logging.getLogger(), Capture()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    credentials = []
    try:
        failures = (
            None,
            ("create", ScriptedFailure(500, body=marker.encode())),
            ("create", ScriptedFailure(400, body=json.dumps({"msg": marker}).encode())),
            ("read", ScriptedFailure(200, body=b"<" + marker.encode())),
            ("read", ScriptedFailure(transport=VendorTransportError("sent", "reset"))),
        )
        for failure in failures:
            world = harness.world()
            credentials.append(world.credential_value)
            spec = world.spec(env={"MARKER": marker}, secret_env_names=frozenset({"MARKER"}))
            binding = _bind(world, spec)
            quote = world.adapter.quote(spec, binding)
            for value in (spec, binding, quote, world.adapter, world.limits):
                note(value)
            request = world.adapter.build_launch_request(spec, binding, quote)
            require(marker in str(request.json_body), "the marker never reached the request")
            note(request)
            if failure is not None:
                world.fail_next(*failure, times=3)
            try:
                result = _launch(world, spec, binding)
                note(result)
                note(result.to_json())
                note(
                    observe_workload(
                        world.adapter, binding, result.external_id, world.sink, **_timing(world)
                    )
                )
                note(
                    cleanup_workload(
                        world.adapter, binding, result.external_id, world.sink, **_timing(world)
                    )
                )
            except ComputeVendorError as error:
                note_error(error)
                note(error.to_json())
            seen.extend(world.sink.lines(binding.token))
            note(world.requests)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    text = "\n".join(seen)
    require(marker not in text, "an environment value leaked")
    require(not any(value in text for value in credentials), "the credential leaked")


def c23_raw_status_allowlist(harness: VendorHarness) -> None:
    world = harness.world()
    raw = world.adapter.observe(_launch(world).external_id).raw_status
    require(raw, "no raw status")
    require(set(raw) <= world.raw_fields, f"unlisted fields {sorted(set(raw) - world.raw_fields)}")
    for name, value in raw.items():
        require(not any(part in name for part in ("env", "ssh", "token")), f"field {name}")
        require(value is None or isinstance(value, (str, int, float)), f"{name} is not a scalar")


def c24_receipt_chain(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    external_id = _launch(world, spec, binding).external_id
    observe_workload(world.adapter, binding, external_id, world.sink, **_timing(world))
    lines = world.sink.lines(binding.token)
    require(verify_chain(lines) == 4, "four chained receipts")
    edited = [lines[0], lines[1].replace('"launch_intent"', '"launch_plan"'), *lines[2:]]
    for broken in (edited, lines[1:], [lines[0], *lines[2:]]):
        try:
            verify_chain(broken)
        except ValueError:
            continue
        raise ConformanceFailure("an altered chain verified")


def c25_synthetic_evidence(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    binding = _bind(world, spec)
    external_id = _launch(world, spec, binding).external_id
    cleanup_workload(world.adapter, binding, external_id, world.sink, **_timing(world))
    classes = {receipt.evidence_class for receipt in world.sink.receipts}
    require(classes == {"synthetic"}, f"synthetic receipts said {sorted(classes)}")


def c26_no_spot_launch(harness: VendorHarness) -> None:
    world = harness.world()
    spec = world.spec()
    spot = world.spec(profile=replace(spec.profile, pricing="spot"))
    _refused(lambda: _launch(world, spot), "invalid_request", "spot_launch_not_supported")
    binding = _bind(world, spec)
    quote = world.adapter.quote(spec, binding)
    decision = enforce_caps(quote, _caps(), world.limits, spec, world.clock.now())
    _refused(
        lambda: world.adapter.launch(spot, binding, quote, decision),
        "invalid_request",
        "spot_launch_not_supported",
    )
    require(not _mutating(world), "a spot launch sent a mutating request")


def c27_pinned_image(harness: VendorHarness) -> None:
    world = harness.world()
    tagged = world.spec(image="registry.test/team/image:latest")
    _refused(lambda: _launch(world, tagged), "invalid_request", "image_not_pinned")
    require(not world.requests, "a request was sent for an unpinned image")
    allowed = harness.world(allow_unpinned_image=True)
    require(_launch(allowed, tagged).created, "the operator allowed a tag")


def c28_caller_watchdog(harness: VendorHarness) -> None:
    world = harness.world(allow_caller_watchdog_deadline=False)
    code = "caller_watchdog_not_allowed"
    if world.adapter.manifest.deadline_enforcement == "caller_watchdog":
        _refused(lambda: _launch(world), "cap_exceeded", code)
        require(not _mutating(world), "launched without an enforced deadline")
        allowed = harness.world(allow_caller_watchdog_deadline=True)
        require(_launch(allowed).created, "the operator allowed it")
        return
    spec = world.spec()
    quote = world.adapter.quote(spec, _bind(world, spec))
    now = world.clock.now()
    enforce_caps(quote, _caps(), world.limits, spec, now)
    watched = replace(quote, deadline_enforcement="caller_watchdog")
    _refused(lambda: enforce_caps(watched, _caps(), world.limits, spec, now), "cap_exceeded", code)


CHECKS: tuple[Callable[[VendorHarness], None], ...] = (
    c01_manifest,
    c02_catalog_rows,
    c03_quote_rounds_up,
    c04_unknown_rate,
    c05_each_cap,
    c06_no_decision_no_launch,
    c07_launch_writes_receipts,
    c08_launch_is_idempotent,
    c09_lost_create_reply,
    c10_failed_lookup_creates_nothing,
    c11_rate_above_quote,
    c12_no_intent_no_launch,
    c13_dry_run,
    c14_lifecycle,
    c15_exit_codes,
    c16_cost_is_an_estimate,
    c17_stop_is_idempotent,
    c18_cleanup_and_settlement,
    c19_cleanup_by_token,
    c20_error_mapping,
    c21_retries,
    c22_secret_hygiene,
    c23_raw_status_allowlist,
    c24_receipt_chain,
    c25_synthetic_evidence,
    c26_no_spot_launch,
    c27_pinned_image,
    c28_caller_watchdog,
)


def run_checks(harness: VendorHarness) -> dict[str, str | None]:
    """Every check's name and its failure, or None. For adapter authors without pytest."""
    results: dict[str, str | None] = {}
    for check in CHECKS:
        try:
            check(harness)
            results[check.__name__] = None
        except (ConformanceFailure, CapExceeded, ComputeVendorError) as failure:
            results[check.__name__] = str(failure)
    return results
