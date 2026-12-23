"""Vast.ai adapter: on-demand container instances on a marketplace of hosts.

The vendor has neither an idempotency key nor an enforced stop time. A launch is found again by
its label, and its deadline is only as good as the process watching it, so the cap gate refuses
every launch until the operator sets ``allow_caller_watchdog_deadline``. Network transfer is
billed outside the hourly rate, so an entry must also set aside ``reserve_cents``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar

from pydantic import Field, StringConstraints

from .compute_vendor_errors import ComputeVendorError, closed_code, scrub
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
    ENV_NAME_RE,
    GPU_TIER_FLOOR_GB,
    CatalogQuery,
    CleanupResult,
    CostObservation,
    GpuOffer,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    LifecycleState,
    OperatorLimits,
    Pricing,
    Quote,
    StopResult,
    Termination,
    VendorManifest,
    WorkloadObservation,
    _Strict,
    tier_for_vram,
    utc_text,
)

VENDOR_ID = "vast"
ID_RE = re.compile(r"^[1-9][0-9]{0,17}$")
# ``env`` is one docker-flag string: a value outside this set is refused, never quoted.
ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]{1,4096}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
LIST_LIMIT = 25
READ_TIMEOUT_SECONDS = 20.0
CREATE_TIMEOUT_SECONDS = 60.0
ON_DEMAND_BASIS = "vendor_offer_total_per_hour"
SPOT_BASIS = "vendor_min_bid_per_hour"

RAW_STATUS_FIELDS = (
    "id",
    "label",
    "actual_status",
    "intended_status",
    "cur_state",
    "next_state",
    "is_bid",
    "dph_base",
    "dph_total",
    "storage_cost",
    "start_date",
    "end_date",
    "duration",
    "gpu_name",
    "num_gpus",
    "geolocation",
    "verification",
    "machine_id",
)

Country = Annotated[str, StringConstraints(pattern=COUNTRY_RE.pattern)]
GpuName = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class VastSettings(_Strict):
    require_datacenter: Annotated[bool, Field(strict=True)] = True
    require_verified: Annotated[bool, Field(strict=True)] = True
    min_reliability: Annotated[float, Field(ge=0.9, le=1.0)] = 0.98
    geolocations: Annotated[list[Country], Field(max_length=16)] = []
    allowed_gpu_names: Annotated[list[GpuName], Field(max_length=64)] = []
    max_offers: Annotated[int, Field(strict=True, ge=1, le=64)] = 20


def _same_gpu(name: str) -> str:
    """The search takes ``RTX_4090`` where an offer says ``RTX 4090``."""
    return name.replace("_", " ").casefold()


class VastAdapter:
    manifest: ClassVar[VendorManifest] = VendorManifest(
        vendor_id=VENDOR_ID,
        adapter_version="1",
        summary="Vast.ai on-demand instances; the caller must enforce the deadline.",
        api_origin="https://console.vast.ai",
        settings_model=VastSettings,
        capabilities=frozenset(
            {"launch", "observe", "stop", "cleanup", "catalog", "quote", "spot_catalog"}
        ),
        host_trust="verified_datacenter",
        deadline_enforcement="caller_watchdog",
        stop_margin_seconds=600,
    )

    def __init__(
        self,
        settings: VastSettings,
        api: VendorApi,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
    ):
        self._settings = settings
        self._api = api
        self._limits = limits
        self._clock = clock
        self.evidence_class = api.evidence_class

    @classmethod
    def open(
        cls,
        *,
        settings: VastSettings | None,
        credential: VendorCredential,
        transport: VendorHttpTransport,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
    ) -> VastAdapter:
        api = VendorApi(VENDOR_ID, transport, credential)
        if limits.reserve_cents == 0:
            raise api.error("invalid_request", "reserve_required", "open")
        return cls(settings or VastSettings(), api, limits, clock)

    # -- requests --------------------------------------------------------------------------

    def _failure(
        self, request: VendorHttpRequest, response: VendorHttpResponse
    ) -> ComputeVendorError:
        """Error bodies vary in shape: only a closed ``error`` word is kept, never ``msg``."""
        body = parse_object(response.body) or {}
        code = closed_code(body.get("error"), "") or None
        if response.status == 400:
            return self._api.http_error(request, response, code)
        return self._api.http_error(request, response)

    def _object(self, request: VendorHttpRequest, response: VendorHttpResponse) -> dict[str, Any]:
        if response.status != 200:
            raise self._failure(request, response)
        body = self._api.json_object(request, response)
        if body.get("success") is False:
            raise self._api.error(
                "vendor_internal",
                closed_code(body.get("error"), "vendor_refused"),
                request.operation,
                retryable=False,
                effect_unknown=request.mutating,
                http_status=200,
            )
        return body

    def _id(self, value: Any, operation: str) -> str:
        text = str(value) if type(value) is int else value
        if not isinstance(text, str) or not ID_RE.fullmatch(text):
            raise self._api.error("invalid_request", "external_id_invalid", operation)
        return text

    def _list(
        self, column: str, value: str | int
    ) -> tuple[list[dict[str, Any]], VendorHttpResponse]:
        """Every instance whose ``column`` equals ``value``. A reply that shows the filter was
        not applied, or that has another page, proves no absence and is refused."""
        request = VendorHttpRequest(
            "GET",
            "/api/v1/instances",
            (
                ("limit", str(LIST_LIMIT)),
                ("select_filters", json.dumps({column: {"eq": value}}, separators=(",", ":"))),
                ("select_cols", json.dumps(list(RAW_STATUS_FIELDS), separators=(",", ":"))),
            ),
            operation="list_instances",
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        body = self._object(request, response)
        rows = body.get("instances")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise self._api.malformed(request, response)
        if any(type(row.get("id")) is not int for row in rows):
            raise self._api.malformed(request, response)
        code = None
        if any(row.get(column) != value for row in rows):
            code = "filter_not_applied"
        elif body.get("next_token") is not None:
            code = "list_truncated"
        if code is not None:
            raise self._api.error("vendor_internal", code, "list_instances", retryable=False)
        return rows, response

    def check_credential(self) -> None:
        request = VendorHttpRequest(
            "GET",
            "/api/v1/instances",
            (("limit", "1"),),
            operation="list_instances",
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        self._object(request, self._api.send(request))

    # -- catalog and quote -----------------------------------------------------------------

    def _regions(self, wanted: tuple[str, ...], operation: str) -> list[str]:
        allowed = self._settings.geolocations
        if any(not COUNTRY_RE.fullmatch(region) for region in wanted):
            raise self._api.error("invalid_request", "region_unsupported", operation)
        if allowed and not set(wanted) <= set(allowed):
            raise self._api.error("invalid_request", "region_not_allowed", operation)
        return sorted(wanted or allowed)

    def _search(
        self,
        *,
        pricing: Pricing,
        gpu_count: int,
        disk_gb: int,
        tier: str | None,
        vendor_gpu_id: str | None,
        regions: tuple[str, ...],
        min_vcpus: int | None = None,
        min_memory_gb: int | None = None,
        operation: str,
    ) -> list[tuple[GpuOffer | None, dict[str, Any]]]:
        """Offers cheapest first; the first item is None for one that cannot be priced."""
        settings = self._settings
        names = settings.allowed_gpu_names
        if vendor_gpu_id is not None:
            if names and _same_gpu(vendor_gpu_id) not in map(_same_gpu, names):
                raise self._api.error("invalid_request", "gpu_not_allowed", operation)
            names = [vendor_gpu_id]
        body: dict[str, Any] = {
            "limit": settings.max_offers,
            "type": "on-demand" if pricing == "on_demand" else "bid",
            "rentable": {"eq": True},
            "rented": {"eq": False},
            "reliability": {"gte": settings.min_reliability},
            "num_gpus": {"eq": gpu_count},
            "disk_space": {"gte": disk_gb},
            "allocated_storage": disk_gb,
            "order": [["dph_total" if pricing == "on_demand" else "min_bid", "asc"]],
        }
        if settings.require_verified:
            body["verified"] = {"eq": True}
        if settings.require_datacenter:
            body["datacenter"] = {"eq": True}
        if tier is not None:
            body["gpu_ram"] = {"gte": GPU_TIER_FLOOR_GB[tier] * 1000}  # megabytes
        if min_vcpus is not None:
            body["cpu_cores_effective"] = {"gte": min_vcpus}
        if min_memory_gb is not None:
            body["cpu_ram"] = {"gte": min_memory_gb * 1000}
        if places := self._regions(regions, operation):
            body["geolocation"] = {"in": places}
        if names:
            body["gpu_name"] = {"in": sorted(names)}
        request = VendorHttpRequest(
            "POST",
            "/api/v0/bundles",
            json_body=body,
            operation="search_offers",
            mutating=False,  # a search, although it is a POST
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        rows = self._object(request, response).get("offers")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise self._api.malformed(request, response)
        wanted = {_same_gpu(name) for name in names}
        kept = []
        for row in rows:
            name, ram = row.get("gpu_name"), row.get("gpu_ram")
            if (
                type(row.get("id")) is not int
                or not ID_RE.fullmatch(str(row["id"]))
                or not isinstance(name, str)
                or not 0 < len(name) <= 128
                or type(ram) not in (int, float)
                or not 0 < ram < 10**8
                or row.get("num_gpus") != gpu_count
                or (wanted and _same_gpu(name) not in wanted)
                or (found := tier_for_vram(int(ram) // 1000)) is None
                or (tier is not None and found != tier)
            ):
                continue
            kept.append((self._offer(row, pricing), row))
        return sorted(
            kept,
            key=lambda item: (
                item[0] is None,
                Decimal(0) if item[0] is None else Decimal(item[0].hourly_rate_usd or 0),
                item[1]["id"],
            ),
        )

    def _offer(self, row: Mapping[str, Any], pricing: Pricing) -> GpuOffer | None:
        on_demand = pricing == "on_demand"
        rate = parse_rate_usd(row.get("dph_total" if on_demand else "min_bid"))
        if rate is None:
            return None
        settings, place = self._settings, row.get("geolocation")
        vram = int(row["gpu_ram"]) // 1000
        trusted = settings.require_datacenter and settings.require_verified
        return GpuOffer(
            vendor_id=VENDOR_ID,
            offer_id=str(row["id"]),
            vendor_gpu_id=row["gpu_name"],
            display_name=scrub(row["gpu_name"])[:80],
            tier=tier_for_vram(vram),  # type: ignore[arg-type]
            vram_gb=vram,
            gpu_count=row["num_gpus"],
            vcpus=_whole(row.get("cpu_cores_effective")),
            memory_gb=_whole(row.get("cpu_ram"), 1000),
            region=scrub(place)[:80] if isinstance(place, str) and place else None,
            pricing=pricing,
            availability="available",
            host_trust="verified_datacenter" if trusted else "community",
            hourly_rate_usd=rate_text(rate),
            rate_basis=ON_DEMAND_BASIS if on_demand else SPOT_BASIS,
            observed_at=utc_text(self._clock()),
        )

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]:
        found = self._search(
            pricing=query.pricing or "on_demand",
            gpu_count=query.gpu_count,
            disk_gb=query.disk_gb,
            tier=query.tier,
            vendor_gpu_id=query.vendor_gpu_id,
            regions=query.regions,
            operation="search_offers",
        )
        return tuple(offer for offer, _ in found if offer is not None)[: query.limit]

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote:
        """The cheapest matching offer. If even that one is over the operator's hourly ceiling,
        the gate refuses it by name."""
        profile = spec.profile
        found = self._search(
            pricing=profile.pricing,
            gpu_count=profile.gpu_count,
            disk_gb=profile.disk_gb,
            tier=profile.tier,
            vendor_gpu_id=profile.vendor_gpu_id,
            regions=profile.regions,
            min_vcpus=profile.min_vcpus,
            min_memory_gb=profile.min_memory_gb,
            operation="quote",
        )
        if not found:
            raise self._api.error("quota_capacity", "no_offer", "quote")
        offer = found[0][0]
        return build_quote(
            spec=spec,
            binding=binding,
            offer=offer,
            hourly_rate=None if offer is None else parse_rate_usd(offer.hourly_rate_usd),
            rate_basis=ON_DEMAND_BASIS if profile.pricing == "on_demand" else SPOT_BASIS,
            # The search prices ``allocated_storage`` into the total.
            storage_included=True,
            limits=self._limits,
            manifest=self.manifest,
            now=self._clock(),
            unmetered=("network_transfer",),
        )

    # -- launch ----------------------------------------------------------------------------

    def _env(self, spec: LaunchSpec) -> str:
        for name, value in spec.env.items():
            if not ENV_NAME_RE.fullmatch(name) or not ENV_VALUE_RE.fullmatch(value):
                raise self._api.error(
                    "invalid_request", "env_value_unrepresentable", "create_instance"
                )
        return " ".join(f"-e {name}={value}" for name, value in sorted(spec.env.items()))

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest:
        if spec.entrypoint:
            raise self._api.error(
                "invalid_request", "entrypoint_override_unsupported", "create_instance"
            )
        offer_id = self._id(quote.offer_id, "create_instance")
        return VendorHttpRequest(
            "PUT",
            f"/api/v0/asks/{offer_id}/",
            json_body={
                "image": spec.image,
                "label": binding.workload_name,
                "disk": spec.profile.disk_gb,
                "runtype": "args",  # keeps the image entrypoint; no SSH or notebook port
                "args": list(spec.command),
                "env": self._env(spec),
                "target_state": "running",
                "cancel_unavail": True,
            },
            operation="create_instance",
            mutating=True,
            timeout_seconds=CREATE_TIMEOUT_SECONDS,
        )

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, decision: CapDecision
    ) -> LaunchResult:
        require_launchable(VENDOR_ID, spec, self._limits)
        check_decision(decision, spec, binding, quote, self._clock())
        request = self.build_launch_request(spec, binding, quote)
        response = self._api.send(request)
        if response.status in (404, 410):
            raise self._api.error(
                "quota_capacity", "offer_gone", request.operation, http_status=response.status
            )
        contract = self._object(request, response).get("new_contract")
        if type(contract) is not int or not ID_RE.fullmatch(str(contract)):
            raise self._api.malformed(request, response)
        external_id = str(contract)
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
        """Read the new instance once: its rate and label must be what was quoted and sent. An
        instance that cannot be read cannot be shown to be within the quote."""
        try:
            observation = self.observe(external_id)
            verify_launched_rate(quote, observation.cost.hourly_rate_usd)
        except ComputeVendorError as error:
            return None, error
        if observation.workload_name != binding.workload_name:
            return None, self._api.error(
                "vendor_internal", "launch_echo_mismatch", "create_instance", retryable=False
            )
        return observation, None

    def _remove(self, external_id: str, workload_name: str) -> bool:
        """Delete an instance this launch must not keep; False when it may still exist. A 404
        for an instance created a moment ago may only mean that it is not visible yet, so that
        answer counts only when both lists agree."""
        try:
            deleted = self.cleanup(external_id)
        except ComputeVendorError:
            return False
        if deleted.basis == "already_absent":
            return self.confirm_settled(external_id, workload_name).settled
        return True

    # -- observe ---------------------------------------------------------------------------

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]:
        rows, response = self._list("label", workload_name)
        return tuple(self._observation(row, response) for row in rows)

    def observe(self, external_id: str) -> WorkloadObservation:
        external_id = self._id(external_id, "read_instance")
        request = VendorHttpRequest(
            "GET",
            f"/api/v0/instances/{external_id}",
            operation="read_instance",
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status != 404:
            row = self._object(request, response).get("instances")
            if isinstance(row, dict) and row:
                if str(row.get("id")) != external_id:
                    raise self._api.malformed(request, response)
                return self._observation(row, response)
            if row not in (None, {}, []):
                raise self._api.malformed(request, response)
        # The vendor does not document how a missing instance reads: ask the list instead.
        rows, response = self._list("id", int(external_id))
        if rows:
            return self._observation(rows[0], response)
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

    def _observation(
        self, row: Mapping[str, Any], response: VendorHttpResponse
    ) -> WorkloadObservation:
        now = self._clock()
        actual, label = row.get("actual_status"), row.get("label")
        state, termination = _lifecycle(actual, row.get("intended_status"))
        started = _epoch(row.get("start_date"))
        vendor_state = "not_reported" if actual is None else closed_code(actual, "unrecognized")
        return WorkloadObservation(
            vendor_id=VENDOR_ID,
            external_id=str(row["id"]),
            workload_name=scrub(label)[:200] if isinstance(label, str) else None,
            state=state,
            vendor_state=vendor_state,
            termination=termination,
            cost=_cost(row, started, now),
            started_at=None if started is None else utc_text(started),
            observed_at=utc_text(now),
            deadline_at=None,
            raw_status=allowlist(row, RAW_STATUS_FIELDS),
            raw_digest=response.body_sha256,
        )

    # -- stop and cleanup ------------------------------------------------------------------

    def stop(self, external_id: str) -> StopResult:
        """Reads first, because the vendor answers a repeated stop like the first. An exited
        container is still told to stop unless the vendor already intends that."""
        external_id = self._id(external_id, "stop_instance")
        before = None
        try:
            before = self.observe(external_id)
        except ComputeVendorError:
            pass  # an unreadable instance is stopped all the same
        if before is not None and before.state == "terminated":
            return StopResult(external_id, "terminated", "absent", before)
        if before is not None and before.termination == Termination("stopped"):
            return StopResult(external_id, before.state, "already_stopped", before)
        request = VendorHttpRequest(
            "PUT",
            f"/api/v0/instances/{external_id}",
            json_body={"state": "stopped"},
            operation="stop_instance",
            mutating=True,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status == 404:
            return StopResult(external_id, "terminated", "absent")
        self._object(request, response)
        try:
            after = self.observe(external_id)
        except ComputeVendorError:
            return StopResult(external_id, "stopping", "stopped")
        return StopResult(external_id, after.state, "stopped", after)

    def cleanup(self, external_id: str) -> CleanupResult:
        external_id = self._id(external_id, "destroy_instance")
        request = VendorHttpRequest(
            "DELETE",
            f"/api/v0/instances/{external_id}",
            operation="destroy_instance",
            mutating=True,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status == 404:
            return CleanupResult((external_id,), False, "already_absent")
        if self._object(request, response).get("success") is not True:
            raise self._api.malformed(request, response)
        return CleanupResult((external_id,), False, "deleted")

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult:
        try:
            by_id, _ = self._list("id", int(self._id(external_id, "list_instances")))
            by_label, _ = self._list("label", workload_name)
        except ComputeVendorError:
            return CleanupResult((external_id,), False, "already_absent")
        reads = ("list_instances_by_id", "list_instances_by_label")
        return CleanupResult((external_id,), not by_id and not by_label, "already_absent", reads)


def _whole(value: Any, unit: int = 1) -> int | None:
    if type(value) not in (int, float) or not 0 < value < 10**9:
        return None
    return int(value) // unit or None


def _epoch(value: Any) -> datetime | None:
    if type(value) not in (int, float) or not 0 < value < 4 * 10**9:
        return None
    return datetime.fromtimestamp(value, UTC)


def _lifecycle(actual: Any, intended: Any) -> tuple[LifecycleState, Termination | None]:
    """The documented status pairs. Anything unlisted is ``unknown``, never terminal. The vendor
    reports no exit code, so an exit by itself says nothing about success."""
    if actual in (None, "loading", "created", "scheduling") and intended == "running":
        return "provisioning", None
    if actual == "running":
        return "running", None
    if actual == "stopping":
        return "stopping", None
    if actual in ("exited", "stopped") and intended == "stopped":
        return "exited", Termination("stopped")
    if actual == "exited" and intended == "running":
        return "exited", Termination("unknown")
    if actual == "offline":
        return "failed", Termination("vendor_failure")
    return "unknown", None


def _cost(row: Mapping[str, Any], started: datetime | None, now: datetime) -> CostObservation:
    rate, duration = parse_rate_usd(row.get("dph_total")), row.get("duration")
    runtime = None
    if started is not None:
        runtime = max(0, math.ceil((now - started).total_seconds()))
    elif type(duration) in (int, float) and 0 <= duration < 10**9:
        runtime = math.ceil(duration)
    known = rate is not None and runtime is not None
    return CostObservation(
        hourly_rate_usd=rate_text(rate),
        runtime_seconds=runtime,
        estimated_cents=cents_ceil(rate, runtime) if known else None,  # type: ignore[arg-type]
        billed_cents=None,
        basis="rate_times_runtime_estimate" if known else "unknown",
        final=False,
        billing_active=True,  # a stopped instance still pays for its disk
    )


ADAPTER = VastAdapter
