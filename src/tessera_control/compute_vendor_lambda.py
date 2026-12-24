"""Lambda Cloud adapter: on-demand GPU virtual machines (REST v1).

The vendor rents machines, not containers: the image runs through a cloud-init ``docker run``,
and the end of the container is not reported and does not end billing. There is no idempotency
key, no unpaid stop and no enforced stop time. A stop is a termination, a launch is found again
by its name, and the cap gate refuses every launch until the operator sets
``allow_caller_watchdog_deadline``.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar

from pydantic import Field, StringConstraints

from .compute_vendor_errors import ComputeVendorError, ErrorKind, closed_code, scrub
from .compute_vendor_http import (
    VendorApi,
    VendorHttpRequest,
    VendorHttpResponse,
    VendorHttpTransport,
    allowlist,
    parse_object,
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
    GpuOffer,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    LifecycleState,
    OperatorLimits,
    Quote,
    StopResult,
    Termination,
    VendorManifest,
    WorkloadObservation,
    _Strict,
    parse_utc,
    tier_for_vram,
    utc_text,
)

VENDOR_ID = "lambda"
INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
INSTANCE_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REGION_PATTERN = r"^[a-z][a-z0-9-]{1,31}$"
NAME_PATTERN = r"^[!-~]([ -~]{0,62}[!-~])?$"  # printable ASCII, no space at either end
READ_TIMEOUT_SECONDS = 20.0
CREATE_TIMEOUT_SECONDS = 60.0
MAX_USER_DATA_BYTES = 1_000_000
RATE_BASIS = "instance_type_list"
# Pauses between reads of a machine just launched. The vendor allows about one request a second,
# so the read right after a create is often refused although the machine is fine.
VERIFY_PAUSES_SECONDS = (2.0, 4.0, 8.0, 15.0)
VERIFY_RETRY_AFTER_CAP_SECONDS = 30

RAW_STATUS_FIELDS = (
    "id",
    "name",
    "status",
    "region.name",
    "instance_type.name",
    "instance_type.price_cents_per_hour",
    "instance_type.specs.gpus",
    "is_reserved",
    "first_healthy",
)
_LIFECYCLE: dict[str, tuple[LifecycleState, Termination | None]] = {
    "booting": ("provisioning", None),
    "active": ("running", None),
    # Still allocated and still billed: only a termination ends that. ``vendor_state`` says it.
    "unhealthy": ("running", None),
    "terminating": ("stopping", None),
    "terminated": ("terminated", Termination("stopped")),
}
# The vendor's error codes that say more than the HTTP status: kind, code, retryable.
_ERRORS: dict[str, tuple[ErrorKind, str, bool]] = {
    "global/invalid-api-key": ("auth", "credential_rejected", False),
    "global/account-inactive": ("auth", "account_inactive", False),
    "global/quota-exceeded": ("quota_capacity", "quota_exceeded", False),
    "instance-operations/launch/quota-exceeded": ("quota_capacity", "quota_exceeded", False),
    "instance-operations/launch/insufficient-capacity": (
        "quota_capacity",
        "insufficient_capacity",
        False,
    ),
    "global/rate-limited": ("rate_limit", "rate_limited", True),
    "global/rate-limit-exceeded": ("rate_limit", "rate_limited", True),
    "global/invalid-parameters": ("invalid_request", "invalid_parameters", False),
    "global/object-does-not-exist": ("not_found", "not_found", False),
    "global/not-found": ("not_found", "not_found", False),
    "global/internal-error": ("vendor_internal", "server_error", True),
}
# Memory per GPU, for a description that does not state it. The longest name that fits wins.
_VRAM_GB = {
    "a10": 24,
    "a100": 40,
    "a100_80gb": 80,
    "a6000": 48,
    "b200": 180,
    "gh200": 96,
    "h100": 80,
    "h200": 141,
    "rtx6000": 24,
    "v100": 16,
}
_VRAM_RE = re.compile(r"\((\d{1,4}) ?GB\b")
_TYPE_RE = re.compile(r"^gpu_\d+x_([a-z0-9_]+)$")

KeyName = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]
RegionName = Annotated[str, StringConstraints(pattern=REGION_PATTERN)]


class LambdaSettings(_Strict):
    # Names of public keys registered with the vendor. A launch needs one; reads do not.
    ssh_key_names: Annotated[list[KeyName], Field(max_length=16)] = []
    file_system_names: Annotated[list[KeyName], Field(max_length=16)] = []
    region_name: RegionName | None = None  # used when the launch names no region


class LambdaAdapter:
    manifest: ClassVar[VendorManifest] = VendorManifest(
        vendor_id=VENDOR_ID,
        adapter_version="1",
        summary="Lambda Cloud on-demand machines; the caller must enforce the deadline.",
        api_origin="https://cloud.lambda.com",
        settings_model=LambdaSettings,
        capabilities=frozenset({"launch", "observe", "stop", "cleanup", "catalog", "quote"}),
        host_trust="vendor_managed",
        deadline_enforcement="caller_watchdog",
        stop_margin_seconds=600,
    )

    def __init__(
        self,
        settings: LambdaSettings,
        api: VendorApi,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._sleep = sleep
        self._settings = settings
        self._api = api
        self._limits = limits
        self._clock = clock
        self.evidence_class = api.evidence_class

    @classmethod
    def open(
        cls,
        *,
        settings: LambdaSettings | None,
        credential: VendorCredential,
        transport: VendorHttpTransport,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
        sleep: Callable[[float], None] = time.sleep,
    ) -> LambdaAdapter:
        api = VendorApi(VENDOR_ID, transport, credential)
        return cls(settings or LambdaSettings(), api, limits, clock, sleep)

    # -- requests --------------------------------------------------------------------------

    def _failure(
        self, request: VendorHttpRequest, response: VendorHttpResponse
    ) -> ComputeVendorError:
        """Only a known ``code`` is read; ``message`` and ``suggestion`` are never kept. A
        server error stays one whatever its body says, because its effect is not known."""
        base = self._api.http_error(request, response)
        body = parse_object(response.body) or {}
        error = body.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        known = _ERRORS.get(code) if isinstance(code, str) else None
        if known is None or not 400 <= response.status <= 499:
            return base
        kind, closed, retryable = known
        return self._api.error(
            kind,
            closed,
            request.operation,
            retryable=retryable,
            effect_unknown=request.mutating and kind == "vendor_internal",
            http_status=response.status,
            retry_after_seconds=base.retry_after_seconds,
        )

    def _data(self, request: VendorHttpRequest) -> tuple[Any, dict[str, Any], VendorHttpResponse]:
        response = self._api.send(request)
        if response.status != 200:
            raise self._failure(request, response)
        body = self._api.json_object(request, response)
        return body.get("data"), body, response

    def _instance_types(self, operation: str) -> dict[str, Any]:
        request = VendorHttpRequest(
            "GET",
            "/api/v1/instance-types",
            operation=operation,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        data, _, response = self._data(request)
        if not isinstance(data, dict) or not all(isinstance(row, dict) for row in data.values()):
            raise self._api.malformed(request, response)
        return data

    def _id(self, value: Any, operation: str) -> str:
        if not isinstance(value, str) or not INSTANCE_ID_RE.fullmatch(value):
            raise self._api.error("invalid_request", "external_id_invalid", operation)
        return value

    def check_credential(self) -> None:
        self._instance_types("list_instance_types")

    # -- catalog and quote -----------------------------------------------------------------

    def _regions(self, wanted: tuple[str, ...], operation: str) -> tuple[str, ...]:
        if any(not re.fullmatch(REGION_PATTERN, region) for region in wanted):
            raise self._api.error("invalid_request", "region_unsupported", operation)
        default = self._settings.region_name
        return wanted or (() if default is None else (default,))

    def _offers(
        self,
        rows: Mapping[str, Any],
        gpu_count: int,
        regions: tuple[str, ...],
        *,
        min_vcpus: int | None = None,
        min_memory_gb: int | None = None,
        disk_gb: int = 1,
    ) -> list[GpuOffer]:
        """One row per region with capacity, or one unavailable row where there is none."""
        offers = []
        for row in rows.values():
            kind = row.get("instance_type")
            specs = kind.get("specs") if isinstance(kind, dict) else None
            if not isinstance(kind, dict) or not isinstance(specs, dict):
                continue
            name, vram = kind.get("name"), _vram_gb(kind)
            if (
                not isinstance(name, str)
                or not INSTANCE_TYPE_RE.fullmatch(name)
                or vram is None
                or (tier := tier_for_vram(vram)) is None
                or type(specs.get("gpus")) is not int
                or specs["gpus"] != gpu_count
                or (_whole(specs.get("storage_gib")) or 0) < disk_gb
                or (_whole(specs.get("vcpus")) or 0) < (min_vcpus or 0)
                or (_whole(specs.get("memory_gib")) or 0) < (min_memory_gb or 0)
            ):
                continue
            places = row.get("regions_with_capacity_available")
            found = {
                place["name"]
                for place in (places if isinstance(places, list) else [])
                if isinstance(place, dict)
                and isinstance(place.get("name"), str)
                and re.fullmatch(REGION_PATTERN, place["name"])
            }
            if regions:
                found &= set(regions)
            wanted: list[str | None] = [*sorted(found)] or [None]
            text = kind.get("description")
            for region in wanted:
                offers.append(
                    GpuOffer(
                        vendor_id=VENDOR_ID,
                        # A launch needs the region too, so the offer names both.
                        offer_id=name if region is None else f"{region}/{name}",
                        vendor_gpu_id=name,
                        display_name=scrub(text if isinstance(text, str) and text else name)[:80],
                        tier=tier,
                        vram_gb=vram,
                        gpu_count=gpu_count,
                        vcpus=_whole(specs.get("vcpus")),
                        memory_gb=_whole(specs.get("memory_gib")),
                        region=region,
                        pricing="on_demand",
                        availability="unavailable" if region is None else "available",
                        host_trust="vendor_managed",
                        hourly_rate_usd=rate_text(_rate(kind)),
                        rate_basis=RATE_BASIS,
                        observed_at=utc_text(self._clock()),
                    )
                )
        return offers

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]:
        if query.pricing == "spot":  # the vendor sells on-demand machines only
            return ()
        regions = self._regions(query.regions, "list_instance_types")
        offers = [
            offer
            for offer in self._offers(
                self._instance_types("list_instance_types"),
                query.gpu_count,
                regions,
                disk_gb=query.disk_gb,
            )
            if query.tier in (None, offer.tier)
            and query.vendor_gpu_id in (None, offer.vendor_gpu_id)
        ]
        return tuple(sorted(offers, key=_cheapest_first)[: query.limit])

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote:
        profile = spec.profile
        if profile.pricing != "on_demand":
            raise self._api.error("invalid_request", "pricing_unsupported", "quote")
        regions = self._regions(profile.regions, "quote")
        offers = [
            offer
            for offer in self._offers(
                self._instance_types("quote"),
                profile.gpu_count,
                regions,
                min_vcpus=profile.min_vcpus,
                min_memory_gb=profile.min_memory_gb,
                disk_gb=profile.disk_gb,
            )
            if profile.tier in (None, offer.tier)
            and profile.vendor_gpu_id in (None, offer.vendor_gpu_id)
        ]
        in_stock = [offer for offer in offers if offer.availability == "available"]
        if not in_stock:
            raise self._api.error(
                "quota_capacity", "no_capacity" if offers else "no_offer", "quote"
            )
        offer = min(in_stock, key=_cheapest_first)
        return build_quote(
            spec=spec,
            binding=binding,
            offer=offer,
            hourly_rate=parse_rate_usd(offer.hourly_rate_usd),
            rate_basis=RATE_BASIS,
            storage_included=True,
            limits=self._limits,
            manifest=self.manifest,
            now=self._clock(),
        )

    # -- launch ----------------------------------------------------------------------------

    def _user_data(self, spec: LaunchSpec, binding: LaunchBinding) -> str:
        """A cloud-init document that runs the image once. It is written as JSON, which is also
        YAML, and the command is a list, which cloud-init quotes itself: no value can turn into
        another flag or a second command."""
        entrypoint = ["--entrypoint", spec.entrypoint[0]] if spec.entrypoint else []
        environment = [
            part for name, value in sorted(spec.env.items()) for part in ("-e", f"{name}={value}")
        ]
        command = [
            *("docker", "run", "--name", binding.workload_name, "--gpus", "all"),
            *("--restart", "no"),
            *environment,
            *entrypoint,
            spec.image,
            *spec.entrypoint[1:],
            *spec.command,
        ]
        text = "#cloud-config\n" + json.dumps({"runcmd": [command]}) + "\n"
        # YAML reads an escaped surrogate pair as two broken characters, and refuses a DEL,
        # which JSON does not escape. A NUL never gets into a ``LaunchSpec``.
        broken = any(
            char == "\x7f" or ord(char) > 0xFFFF or 0xD800 <= ord(char) < 0xE000
            for char in "".join(command)
        )
        if broken or len(text) > MAX_USER_DATA_BYTES:
            raise self._api.error("invalid_request", "user_data_unrepresentable", "launch_instance")
        return text

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest:
        operation = "launch_instance"
        if not self._settings.ssh_key_names:
            raise self._api.error("invalid_request", "ssh_key_names_required", operation)
        region, _, kind = (quote.offer_id or "").partition("/")
        if (
            not re.fullmatch(REGION_PATTERN, region)
            or not INSTANCE_TYPE_RE.fullmatch(kind)
            or kind != quote.vendor_gpu_id
        ):
            raise self._api.error("invalid_request", "offer_id_invalid", operation)
        body: dict[str, Any] = {
            "region_name": region,
            "instance_type_name": kind,
            "ssh_key_names": list(self._settings.ssh_key_names),
            "quantity": 1,
            "name": binding.workload_name,
            "user_data": self._user_data(spec, binding),
        }
        if self._settings.file_system_names:
            body["file_system_names"] = list(self._settings.file_system_names)
        return VendorHttpRequest(
            "POST",
            "/api/v1/instance-operations/launch",
            json_body=body,
            operation=operation,
            mutating=True,
            timeout_seconds=CREATE_TIMEOUT_SECONDS,
        )

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, decision: CapDecision
    ) -> LaunchResult:
        require_launchable(VENDOR_ID, spec, self._limits)
        check_decision(decision, spec, binding, quote, self._clock())
        request = self.build_launch_request(spec, binding, quote)
        data, _, response = self._data(request)
        ids = data.get("instance_ids") if isinstance(data, dict) else None
        if (
            not isinstance(ids, list)
            or len(ids) != 1
            or not isinstance(ids[0], str)
            or not INSTANCE_ID_RE.fullmatch(ids[0])
        ):
            raise self._api.malformed(request, response)
        external_id = ids[0]
        observation, failure = self._verify(external_id, binding, quote)
        if failure is not None or observation is None:
            assert failure is not None
            failure.external_id = external_id
            failure.effect_unknown = not self._remove(external_id, binding.workload_name)
            raise failure
        return LaunchResult(binding, external_id, True, observation, quote)

    def _verify(
        self, external_id: str, binding: LaunchBinding, quote: Quote
    ) -> tuple[WorkloadObservation | None, ComputeVendorError | None]:
        """Read the new machine: its price, name and type must be what was asked for. A read that
        fails for a passing reason, or does not show the machine yet, is repeated a few times.
        One that still cannot be read cannot be shown to be within the quote."""
        try:
            observation = self._read_new(external_id)
            verify_launched_rate(quote, observation.cost.hourly_rate_usd)
        except ComputeVendorError as error:
            return None, error
        if observation.workload_name != binding.workload_name or observation.raw_status.get(
            "instance_type.name"
        ) != scrub(quote.vendor_gpu_id):
            return None, self._api.error(
                "vendor_internal", "launch_echo_mismatch", "launch_instance", retryable=False
            )
        return observation, None

    def _read_new(self, external_id: str) -> WorkloadObservation:
        """The one place where an adapter waits: only this method knows that the machine exists,
        so giving up at the first refused read would terminate a good one."""
        for pause in (*VERIFY_PAUSES_SECONDS, None):
            failure = None
            try:
                observation = self.observe(external_id)
            except ComputeVendorError as error:
                failure = error
            else:
                if observation.vendor_state != "absent":
                    return observation
                failure = self._api.error(
                    "vendor_internal", "launched_not_visible", "read_instance"
                )
            if pause is None or not failure.retryable:
                break
            wanted = min(failure.retry_after_seconds or 0, VERIFY_RETRY_AFTER_CAP_SECONDS)
            self._sleep(max(pause, wanted))
        assert failure is not None
        raise failure

    def _remove(self, external_id: str, workload_name: str) -> bool:
        """Terminate a machine this launch must not keep. True only when it is proved gone: a
        termination takes time, and the machine bills until it is over. A machine the vendor does
        not know yet may still appear, so only an accepted termination can count."""
        try:
            deleted = self.cleanup(external_id)
        except ComputeVendorError:
            return False
        if deleted.basis != "deleted":
            return False
        return self.confirm_settled(external_id, workload_name).settled

    # -- observe ---------------------------------------------------------------------------

    def _list(self) -> tuple[list[dict[str, Any]], VendorHttpResponse]:
        """Every machine of the account. Without paging parameters the vendor returns them all;
        a reply that has another page proves no absence and is refused."""
        request = VendorHttpRequest(
            "GET",
            "/api/v1/instances",
            operation="list_instances",
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        data, body, response = self._data(request)
        if not isinstance(data, list) or not all(
            isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and INSTANCE_ID_RE.fullmatch(row["id"])
            for row in data
        ):
            raise self._api.malformed(request, response)
        if body.get("page_token") is not None:
            raise self._api.error(
                "vendor_internal", "list_truncated", "list_instances", retryable=False
            )
        return data, response

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]:
        rows, response = self._list()
        return tuple(
            self._observation(row, response)
            for row in rows
            if row.get("name") == workload_name and row.get("status") != "terminated"
        )

    def observe(self, external_id: str) -> WorkloadObservation:
        external_id = self._id(external_id, "read_instance")
        request = VendorHttpRequest(
            "GET",
            f"/api/v1/instances/{external_id}",
            operation="read_instance",
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status != 200:
            failure = self._failure(request, response)
            if failure.kind != "not_found":
                raise failure
            return WorkloadObservation(
                vendor_id=VENDOR_ID,
                external_id=external_id,
                workload_name=None,
                state="terminated",
                vendor_state="absent",
                termination=Termination("unknown"),
                cost=CostObservation(None, None, None, None, "unknown", False, False),
                started_at=None,
                observed_at=utc_text(self._clock()),
                deadline_at=None,
                raw_status={},
                raw_digest=response.body_sha256,
            )
        row = self._api.json_object(request, response).get("data")
        if not isinstance(row, dict) or row.get("id") != external_id:
            raise self._api.malformed(request, response)
        return self._observation(row, response)

    def _observation(
        self, row: Mapping[str, Any], response: VendorHttpResponse
    ) -> WorkloadObservation:
        now = self._clock()
        status, name = row.get("status"), row.get("name")
        status = status if isinstance(status, str) else ""
        state, termination = _LIFECYCLE.get(status, ("unknown", None))
        # The only time the vendor reports. Booting before it is not counted in the estimate.
        started = parse_utc(row.get("first_healthy"))
        return WorkloadObservation(
            vendor_id=VENDOR_ID,
            external_id=str(row["id"]),
            workload_name=scrub(name)[:200] if isinstance(name, str) else None,
            state=state,
            vendor_state=closed_code(status, "unrecognized"),
            termination=termination,
            cost=_cost(row.get("instance_type"), state, started, now),
            started_at=None if started is None else utc_text(started),
            observed_at=utc_text(now),
            deadline_at=None,
            raw_status=allowlist(row, RAW_STATUS_FIELDS),
            raw_digest=response.body_sha256,
        )

    # -- stop and cleanup ------------------------------------------------------------------

    def _terminate(self, external_id: str, operation: str) -> bool:
        """False when the vendor does not know the machine (any more)."""
        request = VendorHttpRequest(
            "POST",
            "/api/v1/instance-operations/terminate",
            json_body={"instance_ids": [external_id]},
            operation=operation,
            mutating=True,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status != 200:
            failure = self._failure(request, response)
            if failure.kind == "not_found":
                return False
            raise failure
        data = self._api.json_object(request, response).get("data")
        rows = data.get("terminated_instances") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not any(
            isinstance(row, dict) and row.get("id") == external_id for row in rows
        ):
            raise self._api.malformed(request, response)
        return True

    def stop(self, external_id: str) -> StopResult:
        """Terminates: the vendor has no stop that ends billing."""
        external_id = self._id(external_id, "stop_instance")
        before = None
        try:
            before = self.observe(external_id)
        except ComputeVendorError:
            pass  # an unreadable machine is terminated all the same
        if before is not None and before.state in ("terminated", "stopping"):
            basis = "absent" if before.vendor_state == "absent" else "already_stopped"
            return StopResult(external_id, before.state, basis, before)
        if not self._terminate(external_id, "stop_instance"):
            return StopResult(external_id, "terminated", "absent")
        return StopResult(external_id, "stopping", "stopped")

    def cleanup(self, external_id: str) -> CleanupResult:
        external_id = self._id(external_id, "terminate_instance")
        known = self._terminate(external_id, "terminate_instance")
        return CleanupResult((external_id,), False, "deleted" if known else "already_absent")

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult:
        try:
            absent = self.observe(external_id).state == "terminated"
            rows, _ = self._list()
        except ComputeVendorError:
            return CleanupResult((external_id,), False, "already_absent")
        live = any(
            row.get("status") != "terminated"
            and (row["id"] == external_id or row.get("name") == workload_name)
            for row in rows
        )
        reads = ("read_instance", "list_instances")
        return CleanupResult((external_id,), absent and not live, "already_absent", reads)


def _whole(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _rate(kind: Any) -> Decimal | None:
    """The machine's hourly price. The vendor documents whole cents: anything else is unknown."""
    cents = kind.get("price_cents_per_hour") if isinstance(kind, Mapping) else None
    if type(cents) is not int or not 0 < cents < 10**9:
        return None
    return parse_rate_usd(Decimal(cents) / Decimal(100))


def _vram_gb(kind: Mapping[str, Any]) -> int | None:
    """Memory of one GPU, as the description states it (``1x A10 (24 GB PCIe)``), else by the
    type name. A model nobody here knows is None, and such a type is not offered."""
    for field in ("gpu_description", "description"):
        text = kind.get(field)
        if isinstance(text, str) and (found := _VRAM_RE.search(text)):
            return int(found[1])
    name = kind.get("name")
    match = _TYPE_RE.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        return None
    model = match[1]
    fits = [known for known in _VRAM_GB if model == known or model.startswith(known + "_")]
    return _VRAM_GB[max(fits, key=len)] if fits else None


def _cheapest_first(offer: GpuOffer) -> tuple[bool, bool, Decimal, str]:
    """In stock before not, priced before not, then by price."""
    rate = offer.hourly_rate_usd
    return offer.availability != "available", rate is None, Decimal(rate or 0), offer.offer_id


def _cost(
    kind: Any, state: LifecycleState, started: datetime | None, now: datetime
) -> CostObservation:
    rate = _rate(kind)
    runtime = None
    # The vendor does not say when a terminated machine ended.
    if started is not None and state != "terminated":
        runtime = max(0, math.ceil((now - started).total_seconds()))
    known = rate is not None and runtime is not None
    return CostObservation(
        hourly_rate_usd=rate_text(rate),
        runtime_seconds=runtime,
        estimated_cents=cents_ceil(rate, runtime) if known else None,  # type: ignore[arg-type]
        billed_cents=None,
        basis="rate_times_runtime_estimate" if known else "unknown",
        final=False,
        billing_active=state != "terminated",
    )


ADAPTER = LambdaAdapter
