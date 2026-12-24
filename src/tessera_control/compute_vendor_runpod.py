"""RunPod adapter: on-demand GPU pods over the v2 REST API.

Three vendor features carry the contract: ``Idempotency-Key`` on create, ``stopAt`` (a stop the
vendor performs even when this process is gone), and ``restarts.policy: NEVER`` with the last
exit code reported back. The pod object echoes the environment, so only allowlisted fields of
it are ever kept.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal

from pydantic import Field, StringConstraints

from .compute_vendor_errors import ComputeVendorError, closed_code, scrub
from .compute_vendor_http import (
    VendorApi,
    VendorHttpRequest,
    VendorHttpResponse,
    VendorHttpTransport,
    allowlist,
)
from .compute_vendor_money import (
    CapDecision,
    amount_cents_ceil,
    build_quote,
    cents_ceil,
    check_decision,
    parse_amount_usd,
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

VENDOR_ID = "runpod"
POD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DATA_CENTER_PATTERN = r"^[A-Z]{2}-[A-Z0-9]{2,3}-[0-9]{1,2}$"
LIST_PAGE_SIZE = 1000
MAX_LIST_PAGES = 5
READ_TIMEOUT_SECONDS = 20.0
CREATE_TIMEOUT_SECONDS = 60.0
RATE_BASIS = "vendor_list_price_per_gpu_hour"

RAW_STATUS_FIELDS = (
    "id",
    "name",
    "status",
    "cloud",
    "dataCenterId",
    "cost",
    "createdAt",
    "startedAt",
    "stopAt",
    "locked",
    "disk",
    "restarts.policy",
    "restarts.count",
    "restarts.lastExitCode",
    "gpu.id",
    "gpu.count",
)
_STATES: dict[str, LifecycleState] = {
    "PROVISIONING": "provisioning",
    "STARTING": "provisioning",
    "RUNNING": "running",
    "EXITED": "exited",
    "ERROR": "failed",
    "TERMINATED": "terminated",
}
_BILLING = {
    "PROVISIONING": True,
    "STARTING": True,
    "RUNNING": True,
    "EXITED": False,
    "TERMINATED": False,
}
_AVAILABILITY = {
    "HIGH": "available",
    "MEDIUM": "available",
    "LOW": "limited",
    "NONE": "unavailable",
}

DataCenterId = Annotated[str, StringConstraints(pattern=DATA_CENTER_PATTERN)]
GpuId = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class RunPodSettings(_Strict):
    cloud: Literal["SECURE", "COMMUNITY"] = "SECURE"
    data_center_ids: Annotated[list[DataCenterId], Field(max_length=16)] = []
    allowed_gpu_ids: Annotated[list[GpuId], Field(max_length=64)] = []  # empty: any
    # How old a billing bucket must be before its amount is taken as final.
    billing_settle_seconds: Annotated[int, Field(strict=True, ge=3600, le=604800)] = 7200


class RunPodAdapter:
    manifest: ClassVar[VendorManifest] = VendorManifest(
        vendor_id=VENDOR_ID,
        adapter_version="1",
        summary="RunPod on-demand GPU pods (REST v2) with a vendor-enforced stop time.",
        api_origin="https://api.runpod.io",
        settings_model=RunPodSettings,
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
        stop_margin_seconds=300,
    )

    def __init__(
        self,
        settings: RunPodSettings,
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
        settings: RunPodSettings | None,
        credential: VendorCredential,
        transport: VendorHttpTransport,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
    ) -> RunPodAdapter:
        api = VendorApi(VENDOR_ID, transport, credential)
        return cls(settings or RunPodSettings(), api, limits, clock)

    # -- requests --------------------------------------------------------------------------

    def _get(
        self, operation: str, path: str, query: tuple[tuple[str, str], ...] = ()
    ) -> tuple[VendorHttpRequest, VendorHttpResponse]:
        request = VendorHttpRequest(
            "GET", path, query, operation=operation, timeout_seconds=READ_TIMEOUT_SECONDS
        )
        return request, self._api.send(request)

    def _get_object(
        self, operation: str, path: str, query: tuple[tuple[str, str], ...] = ()
    ) -> tuple[VendorHttpRequest, VendorHttpResponse, dict[str, Any]]:
        request, response = self._get(operation, path, query)
        if response.status != 200:
            raise self._api.http_error(request, response)
        return request, response, self._api.json_object(request, response)

    def _pod_path(self, external_id: str, operation: str) -> str:
        if not isinstance(external_id, str) or not POD_ID_RE.fullmatch(external_id):
            raise self._api.error("invalid_request", "external_id_invalid", operation)
        return f"/v2/pods/{external_id}"

    def check_credential(self) -> None:
        self._get_object("read_account", "/v2/account")

    # -- catalog and quote -----------------------------------------------------------------

    def _gpu_types(self, count: int) -> list[Mapping[str, Any]]:
        request, response, body = self._get_object(
            "read_catalog",
            "/v2/catalog/gpus",
            (
                ("include", "AVAILABILITY"),
                ("product", "POD"),
                ("count", str(count)),
                ("cloud", self._settings.cloud),
            ),
        )
        rows = body.get("gpus")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise self._api.malformed(request, response)
        return rows

    def _container_disk_rate(self) -> Decimal | None:
        """USD per GB-month of container disk, charged on top of the GPU price. The vendor
        lists it per data center and says it is the same in all; the highest is used. None
        when any data center's price cannot be read: then the exposure is unknown."""
        request, response, body = self._get_object("read_data_centers", "/v2/catalog/datacenters")
        rows = body.get("dataCenters")
        if not isinstance(rows, list):
            raise self._api.malformed(request, response)
        rates = []
        for row in rows:
            price = row.get("podDiskPrice") if isinstance(row, dict) else None
            value = price.get("containerDiskPerGbMonth") if isinstance(price, dict) else None
            rates.append(parse_amount_usd(value))
        if not rates or None in rates:
            return None
        return max(rate for rate in rates if rate is not None)

    @property
    def _cloud(self) -> str:
        return self._settings.cloud.lower()

    def _offers(
        self, row: Mapping[str, Any], count: int, regions: tuple[str, ...]
    ) -> list[GpuOffer]:
        gpu_id, memory = row.get("id"), row.get("memory")
        maximum = row.get("maxCount")
        maximum = maximum.get(self._cloud) if isinstance(maximum, dict) else None
        if (
            not isinstance(gpu_id, str)
            or not 0 < len(gpu_id) <= 128
            or type(memory) is not int
            or (tier := tier_for_vram(memory)) is None
            or row.get(self._cloud) is not True
            or type(maximum) is not int
            or count > maximum
        ):
            return []
        price = row.get("price")
        rate = parse_rate_usd(price.get(self._cloud) if isinstance(price, dict) else None)
        centers: list[tuple[str | None, Any]] = [
            (item["id"], item.get("availability"))
            for item in row.get("dataCenters") or []
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
        if regions:
            centers = [item for item in centers if item[0] in regions]
        else:
            centers = [(None, row.get("availability")), *centers]
        return [
            GpuOffer(
                vendor_id=VENDOR_ID,
                offer_id=gpu_id,
                vendor_gpu_id=gpu_id,
                display_name=scrub(str(row.get("name") or gpu_id))[:80],
                tier=tier,
                vram_gb=memory,
                gpu_count=count,
                vcpus=_whole(row.get("minVcpuCount")),
                memory_gb=_whole(row.get("minRam")),
                region=None if region is None else scrub(region)[:80],
                pricing="on_demand",
                availability=_AVAILABILITY.get(level, "unknown"),  # type: ignore[arg-type]
                host_trust="vendor_datacenter" if self._cloud == "secure" else "community",
                hourly_rate_usd=None if rate is None else rate_text(rate * count),
                rate_basis=RATE_BASIS,
                observed_at=utc_text(self._clock()),
            )
            for region, level in centers
            for level in [level if isinstance(level, str) else ""]
        ]

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]:
        if query.pricing == "spot":  # the v2 API has no spot tier
            return ()
        regions = self._regions(query.regions, "read_catalog")
        allowed = self._settings.allowed_gpu_ids
        offers = [
            offer
            for row in self._gpu_types(query.gpu_count)
            for offer in self._offers(row, query.gpu_count, regions)
            if (not allowed or offer.vendor_gpu_id in allowed)
            and query.tier in (None, offer.tier)
            and query.vendor_gpu_id in (None, offer.vendor_gpu_id)
        ]
        return tuple(offers[: query.limit])

    def _regions(self, wanted: tuple[str, ...], operation: str) -> tuple[str, ...]:
        """The data centers to use: the caller's, inside the operator's list when there is one."""
        allowed = tuple(self._settings.data_center_ids)
        if any(not re.fullmatch(DATA_CENTER_PATTERN, region) for region in wanted):
            raise self._api.error("invalid_request", "region_unsupported", operation)
        if allowed and not set(wanted) <= set(allowed):
            raise self._api.error("invalid_request", "region_not_allowed", operation)
        return tuple(sorted(wanted or allowed))

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote:
        profile = spec.profile
        allowed = self._settings.allowed_gpu_ids
        if profile.vendor_gpu_id is not None and allowed and profile.vendor_gpu_id not in allowed:
            raise self._api.error("invalid_request", "gpu_not_allowed", "quote")
        if profile.min_vcpus is not None or profile.min_memory_gb is not None:
            # Not sent on create, so it could not be promised.
            raise self._api.error("invalid_request", "resource_floor_unsupported", "quote")
        regions = self._regions(profile.regions, "quote")
        offers: list[GpuOffer] = []
        for row in self._gpu_types(profile.gpu_count):
            if profile.vendor_gpu_id is not None and row.get("id") != profile.vendor_gpu_id:
                continue
            if allowed and row.get("id") not in allowed:
                continue
            maximum = row.get("maxCount")
            maximum = maximum.get(self._cloud) if isinstance(maximum, dict) else None
            if (
                profile.vendor_gpu_id is not None
                and type(maximum) is int
                and profile.gpu_count > maximum
            ):
                raise self._api.error("invalid_request", "gpu_count_unsupported", "quote")
            found = self._offers(row, profile.gpu_count, regions)
            if profile.vendor_gpu_id is not None and not found:
                if regions and self._offers(row, profile.gpu_count, ()):
                    raise self._api.error("quota_capacity", "no_capacity", "quote")
            offers += [offer for offer in found if profile.tier in (None, offer.tier)]
        in_stock = [offer for offer in offers if offer.availability != "unavailable"]
        if not in_stock and (offers or profile.tier is not None):
            raise self._api.error("quota_capacity", "no_capacity", "quote")
        # Cheapest first; a type without a readable price sorts last and is refused by the gate.
        in_stock.sort(
            key=lambda offer: (
                offer.hourly_rate_usd is None,
                Decimal(offer.hourly_rate_usd or 0),
                offer.vendor_gpu_id,
            )
        )
        offer = in_stock[0] if in_stock else None
        rate = None if offer is None else parse_rate_usd(offer.hourly_rate_usd)
        return build_quote(
            spec=spec,
            binding=binding,
            offer=offer,
            hourly_rate=rate,
            rate_basis=RATE_BASIS,
            storage_included=False,
            storage_rate_usd_per_gb_month=None if rate is None else self._container_disk_rate(),
            limits=self._limits,
            manifest=self.manifest,
            now=self._clock(),
        )

    # -- launch ----------------------------------------------------------------------------

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest:
        body: dict[str, Any] = {
            "name": binding.workload_name,
            "cloud": self._settings.cloud,
            "gpu": {"id": quote.vendor_gpu_id, "count": spec.profile.gpu_count},
            "image": spec.image,
            "env": dict(spec.env),
            "disk": spec.profile.disk_gb,
            "ports": [],
            "stopAt": binding.deadline_at,
            # An exited pod stays readable for its exit code; cleanup deletes it.
            "restarts": {"policy": "NEVER", "terminateOnExit": False},
        }
        if spec.entrypoint:
            body["entrypoint"] = list(spec.entrypoint)
        if spec.command:
            body["cmd"] = list(spec.command)
        if regions := self._regions(spec.profile.regions, "create_pod"):
            body["dataCenterIds"] = list(regions)
        return VendorHttpRequest(
            "POST",
            "/v2/pods",
            headers=(("Idempotency-Key", f"tessera-{binding.token}"),),
            json_body=body,
            operation="create_pod",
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
        if response.status != 201:
            raise self._create_error(request, response, binding)
        pod = self._api.json_object(request, response)
        external_id = pod.get("id")
        if not isinstance(external_id, str) or not POD_ID_RE.fullmatch(external_id):
            raise self._api.malformed(request, response)
        failure = self._echo_failure(spec, binding, quote, pod)
        if failure is not None:
            failure.external_id = external_id
            failure.effect_unknown = not self._remove(external_id)
            raise failure
        return LaunchResult(binding, external_id, True, self._observation(pod, response), quote)

    def _echo_failure(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, pod: Mapping[str, Any]
    ) -> ComputeVendorError | None:
        """What the created pod says about itself must be what was asked and priced."""
        try:
            verify_launched_rate(quote, pod.get("cost"))
        except ComputeVendorError as error:
            return error
        restarts = pod.get("restarts")
        regions = self._regions(spec.profile.regions, "create_pod")
        center = pod.get("dataCenterId")
        if (
            pod.get("name") != binding.workload_name
            or parse_utc(pod.get("stopAt")) != binding.deadline
            or not isinstance(restarts, dict)
            or restarts.get("policy") != "NEVER"
            # Null until the scheduler places it.
            or (regions and center is not None and center not in regions)
        ):
            return self._api.error(
                "vendor_internal", "launch_echo_mismatch", "create_pod", retryable=False
            )
        return None

    def _remove(self, external_id: str) -> bool:
        """Stop and delete a pod this launch must not keep; False when the delete failed, or when
        the vendor does not know the pod: one created a moment ago may not be visible yet."""
        try:
            self.stop(external_id)
        except ComputeVendorError:
            pass  # the delete below ends billing too
        try:
            return self.cleanup(external_id).basis == "deleted"
        except ComputeVendorError:
            return False

    def _create_error(
        self, request: VendorHttpRequest, response: VendorHttpResponse, binding: LaunchBinding
    ) -> ComputeVendorError:
        status = response.status

        def error(kind, code: str, **extra: Any) -> ComputeVendorError:
            return self._api.error(kind, code, request.operation, http_status=status, **extra)

        if status == 400:
            # The vendor does not distinguish "no capacity" from a cross-field rule.
            return error("quota_capacity", "capacity_or_rule_rejected")
        if status == 403:
            return error("auth", "pool_forbidden")
        if status == 409:
            # An account limit, or the key was used with another body or for a deleted pod.
            existing, unknown = None, False
            try:
                existing = next(iter(self.find(binding.workload_name)), None)
            except ComputeVendorError:
                unknown = True
            return error(
                "quota_capacity",
                "account_limit_or_key_conflict",
                effect_unknown=unknown or existing is not None,
                external_id=None if existing is None else existing.external_id,
            )
        if 200 <= status <= 299:
            # 202 is a queued create, never asked for; it might still become a pod.
            code = "unexpected_queued" if status == 202 else "unexpected_status"
            return error("vendor_internal", code, retryable=False, effect_unknown=True)
        return self._api.http_error(request, response)

    # -- observe ---------------------------------------------------------------------------

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]:
        found: list[WorkloadObservation] = []
        cursor = None
        for _ in range(MAX_LIST_PAGES):
            query = [("limit", str(LIST_PAGE_SIZE))]
            if cursor is not None:
                query.append(("cursor", cursor))
            request, response, body = self._get_object("list_pods", "/v2/pods", tuple(query))
            pods, pagination = body.get("pods"), body.get("pagination")
            if (
                not isinstance(pods, list)
                or not all(isinstance(pod, dict) for pod in pods)
                or not isinstance(pagination, dict)
            ):
                raise self._api.malformed(request, response)
            for pod in pods:
                if pod.get("name") == workload_name:
                    if not POD_ID_RE.fullmatch(str(pod.get("id"))):
                        raise self._api.malformed(request, response)
                    found.append(self._observation(pod, response))
            cursor = pagination.get("nextCursor")
            if cursor is None and not pagination.get("hasNextPage"):
                return tuple(found)
            if not isinstance(cursor, str) or not 0 < len(cursor) <= 4096:
                raise self._api.malformed(request, response)
        # Pods beyond the last page read: absence is not proved.
        raise self._api.error("vendor_internal", "list_truncated", "list_pods", retryable=False)

    def observe(self, external_id: str) -> WorkloadObservation:
        path = self._pod_path(external_id, "read_pod")
        request, response = self._get("read_pod", path)
        if response.status == 404:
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
        if response.status != 200:
            raise self._api.http_error(request, response)
        pod = self._api.json_object(request, response)
        if pod.get("id") != external_id:
            raise self._api.malformed(request, response)
        return self._observation(pod, response)

    def _observation(
        self, pod: Mapping[str, Any], response: VendorHttpResponse
    ) -> WorkloadObservation:
        now = self._clock()
        status = pod.get("status") if isinstance(pod.get("status"), str) else ""
        state = _STATES.get(status, "unknown")
        started, stop_at = parse_utc(pod.get("startedAt")), parse_utc(pod.get("stopAt"))
        name = pod.get("name")
        return WorkloadObservation(
            vendor_id=VENDOR_ID,
            external_id=str(pod.get("id")),
            workload_name=scrub(name)[:200] if isinstance(name, str) else None,
            state=state,
            vendor_state=closed_code(status.lower(), "unrecognized"),
            termination=_termination(state, pod.get("restarts"), stop_at, now),
            cost=_cost(pod, status, started, now),
            started_at=None if started is None else utc_text(started),
            observed_at=utc_text(now),
            deadline_at=None if stop_at is None else utc_text(stop_at),
            raw_status=allowlist(pod, RAW_STATUS_FIELDS),
            raw_digest=response.body_sha256,
        )

    # -- stop and cleanup ------------------------------------------------------------------

    def stop(self, external_id: str) -> StopResult:
        path = self._pod_path(external_id, "stop_pod")
        request = VendorHttpRequest(
            "POST",
            f"{path}/action",
            json_body={"action": "stop"},
            operation="stop_pod",
            mutating=True,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status == 404:
            return StopResult(external_id, "terminated", "absent")
        if response.status == 409:
            found = self.observe(external_id)
            if found.state in ("exited", "failed"):
                return StopResult(external_id, found.state, "already_stopped", found)
            if found.state == "terminated":
                return StopResult(external_id, "terminated", "absent", found)
            raise self._api.error("invalid_request", "action_conflict", "stop_pod", http_status=409)
        if response.status != 200:
            raise self._api.http_error(request, response)
        pod = self._api.json_object(request, response)
        if pod.get("id") != external_id:
            raise self._api.malformed(request, response)
        found = self._observation(pod, response)
        return StopResult(external_id, found.state, "stopped", found)

    def cleanup(self, external_id: str) -> CleanupResult:
        request = VendorHttpRequest(
            "DELETE",
            self._pod_path(external_id, "delete_pod"),
            operation="delete_pod",
            mutating=True,
            timeout_seconds=READ_TIMEOUT_SECONDS,
        )
        response = self._api.send(request)
        if response.status == 404:
            return CleanupResult((external_id,), False, "already_absent")
        if response.status == 409:
            raise self._api.error(
                "invalid_request", "cluster_member", "delete_pod", http_status=409
            )
        if response.status != 204:
            raise self._api.http_error(request, response)
        return CleanupResult((external_id,), False, "deleted")

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult:
        try:
            absent = self.observe(external_id).state == "terminated"
            live = [pod for pod in self.find(workload_name) if pod.state != "terminated"]
        except ComputeVendorError:
            return CleanupResult((external_id,), False, "already_absent")
        reads = ("read_pod", "list_pods")
        return CleanupResult((external_id,), absent and not live, "already_absent", reads)

    # -- billing ---------------------------------------------------------------------------

    def billed_cost(self, external_id: str, started_at: str, ended_at: str) -> CostObservation:
        """Billed amounts of whole hourly buckets around the run. No record is unknown, not
        zero; ``final`` only once the pod is gone and the last bucket is old enough."""
        self._pod_path(external_id, "read_pod_billing")
        started, ended = parse_utc(started_at), parse_utc(ended_at)
        if started is None or ended is None or ended < started:
            raise self._api.error("invalid_request", "billing_window_invalid", "read_pod_billing")
        first = started.replace(minute=0, second=0, microsecond=0)
        last = ended.replace(minute=0, second=0, microsecond=0)
        if last < ended or last == first:
            last += timedelta(hours=1)
        request, response, body = self._get_object(
            "read_pod_billing",
            "/v2/billing/pods",
            (
                ("podId", external_id),
                ("bucketSize", "hour"),
                ("startTime", utc_text(first)),
                ("endTime", utc_text(last)),
            ),
        )
        records = body.get("records")
        if not isinstance(records, list):
            raise self._api.malformed(request, response)
        total = Decimal(0)
        for record in records:
            amount = None
            if isinstance(record, dict) and record.get("podId") == external_id:
                amount = parse_amount_usd(record.get("totalAmount"))
            if amount is None:
                raise self._api.malformed(request, response)
            total += amount
        if not records:
            return CostObservation(None, None, None, None, "unknown", False, None)
        settled = self.observe(external_id).state == "terminated"
        age = (self._clock() - last).total_seconds()
        return CostObservation(
            hourly_rate_usd=None,
            runtime_seconds=None,
            estimated_cents=None,
            billed_cents=amount_cents_ceil(total),
            basis="vendor_billed",
            final=settled and age > self._settings.billing_settle_seconds,
            billing_active=False if settled else None,
        )


def _whole(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _termination(
    state: LifecycleState, restarts: Any, stop_at: datetime | None, now: datetime
) -> Termination | None:
    if state == "failed":
        return Termination("vendor_failure")
    if state == "terminated":
        return Termination("unknown")
    if state != "exited":
        return None
    code = restarts.get("lastExitCode") if isinstance(restarts, dict) else None
    if type(code) is int:
        return Termination("completed" if code == 0 else "nonzero_exit", code)
    # A stop clears ``stopAt``, so ``compute_vendor_ops`` also checks the binding's deadline.
    return Termination("deadline" if stop_at is not None and now >= stop_at else "stopped")


def _cost(
    pod: Mapping[str, Any], status: str, started: datetime | None, now: datetime
) -> CostObservation:
    rate = parse_rate_usd(pod.get("cost"))
    runtime_block = pod.get("runtime")
    uptime = runtime_block.get("uptime") if isinstance(runtime_block, dict) else None
    runtime = None
    if status == "RUNNING" and type(uptime) is int and uptime >= 0:
        runtime = uptime
    elif started is not None:
        runtime = max(0, math.ceil((now - started).total_seconds()))
    known = rate is not None and runtime is not None
    return CostObservation(
        hourly_rate_usd=rate_text(rate),
        runtime_seconds=runtime,
        estimated_cents=cents_ceil(rate, runtime) if known else None,  # type: ignore[arg-type]
        billed_cents=None,
        basis="rate_times_runtime_estimate" if known else "unknown",
        final=False,
        billing_active=_BILLING.get(status),
    )


ADAPTER = RunPodAdapter
