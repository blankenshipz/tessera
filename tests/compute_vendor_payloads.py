"""Canned vendor JSON (from the published schemas) and steerable synthetic vendors.

Every workload payload carries fields that must never be kept: an echoed environment, an SSH
block and a token-shaped string. A leak assertion then has something to find.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from tessera_control import compute_vendor_fixture as fixture
from tessera_control.compute_vendor_fixture import (
    ManualClock,
    RecordedRequest,
    ScriptedFailure,
    ScriptedVendorTransport,
    json_reply,
)
from tessera_control.compute_vendor_http import VendorHttpRequest, VendorHttpResponse
from tessera_control.compute_vendor_lambda import RAW_STATUS_FIELDS as LAMBDA_RAW
from tessera_control.compute_vendor_lambda import LambdaAdapter, LambdaSettings
from tessera_control.compute_vendor_modal import RAW_STATUS_FIELDS as MODAL_RAW
from tessera_control.compute_vendor_modal import ModalAdapter, ModalClientError, ModalSettings
from tessera_control.compute_vendor_money import SpendCaps, parse_rate_usd
from tessera_control.compute_vendor_receipts import MemoryReceiptSink
from tessera_control.compute_vendor_runpod import RAW_STATUS_FIELDS as RUNPOD_RAW
from tessera_control.compute_vendor_runpod import RunPodAdapter, RunPodSettings
from tessera_control.compute_vendor_secrets import VendorCredential
from tessera_control.compute_vendor_vast import RAW_STATUS_FIELDS as VAST_RAW
from tessera_control.compute_vendor_vast import VastAdapter, VastSettings
from tessera_control.compute_vendors import LaunchSpec, OperatorLimits, ResourceProfile, utc_text

IMAGE = "registry.test/team/image@sha256:" + "a" * 64
CREDENTIAL = "synthetic-credential-value-0123456789"
LEAK_TOKEN = "leaktokenleaktokenleaktokenleaktoken99"
LEAK_ENV = "leaked-env-value"
AMPLE = SpendCaps(per_launch_cents=1_000_000, remaining_budget_cents=1_000_000)
RUNPOD_GPU = "NVIDIA GeForce RTX 4090"
VAST_GPU = "RTX 4090"
LAMBDA_GPU = "gpu_1x_a10"
MODAL_GPU = "A10"
MODAL_TOKEN_ID = "ak-test-test-test-0000"
MODAL_TOKEN_SECRET = "as-test-test-test-0000"
MODAL_CREDENTIAL = f"{MODAL_TOKEN_ID}:{MODAL_TOKEN_SECRET}"


def limits(**changes: Any) -> OperatorLimits:
    values = {
        "max_hourly_rate_cents": 500,
        "max_launch_cents": 100_000,
        "max_runtime_seconds": 14400,
        **changes,
    }
    return OperatorLimits(**values)


def credential() -> VendorCredential:
    return VendorCredential(CREDENTIAL, source="synthetic")


def spec(gpu: str | None = RUNPOD_GPU, **changes: Any) -> LaunchSpec:
    values: dict[str, Any] = {
        "image": IMAGE,
        "profile": ResourceProfile(vendor_gpu_id=gpu),
        "max_runtime_seconds": 3600,
        "command": ("echo", "hello"),
        "env": {"SETTING": "on"},
        **changes,
    }
    return LaunchSpec(**values)


# -- RunPod ------------------------------------------------------------------------------------


def runpod_gpu(**changes: Any) -> dict[str, Any]:
    return {
        "id": RUNPOD_GPU,
        "name": "RTX 4090",
        "pool": "ADA_24",
        "manufacturer": "NVIDIA",
        "memory": 24,
        "secure": True,
        "community": True,
        "price": {"secure": 0.69, "community": 0.34, "serverless": 1.1},
        "maxCount": {"secure": 4, "community": 2},
        "minVcpuCount": 6,
        "minRam": 41,
        "availability": "HIGH",
        "dataCenters": [
            {"id": "US-TX-3", "name": "US Texas 3", "availability": "HIGH"},
            {"id": "EU-RO-1", "name": "EU Romania 1", "availability": "LOW"},
        ],
        **changes,
    }


def runpod_data_centers(price: Any = 0.1) -> dict[str, Any]:
    disk = {
        "containerDiskPerGbMonth": price,
        "volumeDiskRunningPerGbMonth": 0.1,
        "volumeDiskStoppedPerGbMonth": 0.2,
    }
    return {"dataCenters": [{"id": "US-TX-3", "name": "US Texas 3", "podDiskPrice": disk}]}


def runpod_pod(**changes: Any) -> dict[str, Any]:
    return {
        "id": "pod1abc",
        "name": "tsr-" + "0" * 32,
        "status": "RUNNING",
        "actions": ["stop", "terminate"],
        "image": IMAGE,
        "args": "",
        "disk": 20,
        "mounts": {},
        "ports": [],
        "env": {"SETTING": LEAK_ENV, "JUPYTER_PASSWORD": LEAK_TOKEN},
        "registry": None,
        "cloud": "SECURE",
        "dataCenterId": "US-TX-3",
        "cudaVersion": "12.8",
        "ssh": {"command": f"ssh {LEAK_TOKEN}@ssh.vendor.test"},
        "template": None,
        "cost": 0.69,
        "locked": False,
        "runtime": None,
        "createdAt": "2026-01-01T00:00:00Z",
        "startedAt": "2026-01-01T00:00:00Z",
        "globalNetworking": None,
        "stopAt": None,
        "gpu": {"id": RUNPOD_GPU, "count": 1, "vcpuCount": 6, "memory": 41},
        "restarts": {
            "policy": "NEVER",
            "max": None,
            "terminateOnExit": False,
            "count": 0,
            "lastExitCode": None,
        },
        **changes,
    }


def runpod_list(*pods: dict[str, Any], cursor: str | None = None) -> dict[str, Any]:
    return {"pods": list(pods), "pagination": {"nextCursor": cursor, "hasNextPage": bool(cursor)}}


def problem(status: int, code: str | None = None) -> VendorHttpResponse:
    body = {"title": "Refused", "status": status, "detail": f"about {LEAK_TOKEN}"}
    return json_reply(status, body | ({"code": code} if code else {}))


# -- Vast.ai -----------------------------------------------------------------------------------


def vast_offer(**changes: Any) -> dict[str, Any]:
    return {
        "id": 7001,
        "gpu_name": VAST_GPU,
        "num_gpus": 1,
        "gpu_ram": 24564,
        "cpu_cores_effective": 16.0,
        "cpu_ram": 64312,
        "geolocation": "Texas, US",
        "dph_total": 0.412,
        "dph_base": 0.4,
        "min_bid": 0.2,
        "storage_cost": 0.15,
        "verification": "verified",
        "machine_id": 991,
        "reliability2": 0.995,
        **changes,
    }


def vast_instance(**changes: Any) -> dict[str, Any]:
    return {
        "id": 501,
        "label": "tsr-" + "0" * 32,
        "actual_status": "running",
        "intended_status": "running",
        "cur_state": "running",
        "next_state": "running",
        "is_bid": False,
        "dph_base": 0.4,
        "dph_total": 0.412,
        "storage_cost": 0.15,
        "start_date": 1767225600.0,  # 2026-01-01T00:00:00Z
        "end_date": None,
        "duration": 12.0,
        "gpu_name": VAST_GPU,
        "num_gpus": 1,
        "geolocation": "Texas, US",
        "verification": "verified",
        "machine_id": 991,
        "extra_env": [["SETTING", LEAK_ENV]],
        "onstart": f"echo {LEAK_ENV}",
        "status_msg": f"pull {LEAK_TOKEN}",
        "ssh_host": "ssh1.vendor.test",
        "ssh_port": 2222,
        "jupyter_token": LEAK_TOKEN,
        "image_args": [LEAK_ENV],
        **changes,
    }


def vast_list(*rows: dict[str, Any], next_token: str | None = None) -> dict[str, Any]:
    return {
        "success": True,
        "instances_found": len(rows),
        "total_instances": len(rows),
        "next_token": next_token,
        "instances": list(rows),
    }


# -- Lambda Cloud ------------------------------------------------------------------------------


def lambda_kind(name: str = LAMBDA_GPU, **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "description": "1x A10 (24 GB PCIe)",
        "gpu_description": "A10 (24 GB PCIe)",
        "price_cents_per_hour": 75,
        "specs": {"vcpus": 30, "memory_gib": 200, "storage_gib": 1400, "gpus": 1},
        "architecture": "x86_64",
        **changes,
    }


def lambda_types(*rows: tuple[dict[str, Any], tuple[str, ...]]) -> dict[str, Any]:
    rows = rows or ((lambda_kind(), ("us-east-1", "us-west-1")),)
    return {
        "data": {
            kind["name"]: {
                "instance_type": kind,
                "regions_with_capacity_available": [
                    {"name": region, "description": "Somewhere, USA"} for region in regions
                ],
            }
            for kind, regions in rows
        }
    }


def lambda_instance(**changes: Any) -> dict[str, Any]:
    return {
        "id": "inst1",
        "name": "tsr-" + "0" * 32,
        "ip": "198.51.100.2",
        "private_ip": "10.0.2.100",
        "status": "active",
        "ssh_key_names": ["team-key"],
        "file_system_names": [],
        "region": {"name": "us-east-1", "description": "Somewhere, USA"},
        "instance_type": lambda_kind(),
        "hostname": "198.51.100.2",
        "jupyter_token": LEAK_TOKEN,
        "jupyter_url": f"https://jupyter.vendor.test/?token={LEAK_TOKEN}",
        "user_data": LEAK_ENV,
        "is_reserved": False,
        "first_healthy": "2026-01-01T00:00:00Z",
        **changes,
    }


def lambda_list(*rows: dict[str, Any], page_token: str | None = None) -> dict[str, Any]:
    return {"data": list(rows), "page_token": page_token}


def lambda_error(status: int, code: str, headers: dict[str, str] | None = None):
    error = {"code": code, "message": f"about {LEAK_TOKEN}", "suggestion": f"try {LEAK_TOKEN}"}
    return json_reply(status, {"error": error}, headers)


# -- Modal -------------------------------------------------------------------------------------


def modal_sandbox(**changes: Any) -> dict[str, Any]:
    return {
        "sandbox_id": "sb-1",
        "name": "tsr-" + "0" * 32,
        "state": "running",
        "termination_reason": None,
        "exit_code": None,
        "created_at": "20260101T000000Z",
        "finished_at": None,
        "deadline_at": "20260101T011500Z",
        "hourly_rate_usd": "1.94184",
        # What a careless client might pass on; the allowlist must drop it.
        "env": {"SETTING": LEAK_ENV},
        "command": ["echo", LEAK_ENV],
        "connect_token": LEAK_TOKEN,
        **changes,
    }


# -- steerable worlds --------------------------------------------------------------------------


class _HttpWorld:
    """State of a synthetic vendor behind a scripted transport, one adapter open on it."""

    credential_value = CREDENTIAL

    def __init__(self, operator_limits: OperatorLimits):
        self.limits = operator_limits
        self.clock = ManualClock()
        self.sink = MemoryReceiptSink()
        self.rate: Any = None
        self.launched_rate: Any = ...
        self.lose_reply = False
        self.failures: list[list[Any]] = []
        self.workloads: dict[str, dict[str, Any]] = {}
        self.transport = ScriptedVendorTransport(responder=self._respond)
        self.adapter = self._open()

    @property
    def requests(self):
        return self.transport.requests

    def set_rate(self, rate: Any) -> None:
        self.rate = rate

    def set_launched_rate(self, rate: Any) -> None:
        self.launched_rate = rate

    def lose_next_create_reply(self) -> None:
        self.lose_reply = True

    def fail_next(
        self, target: str, failure: ScriptedFailure, *, after: int = 0, times: int = 1
    ) -> None:
        self.failures.append([target, after, times, failure])

    def _respond(self, request: VendorHttpRequest):
        target = self._target(request)
        for item in self.failures:
            if item[0] == target:
                if item[1]:
                    item[1] -= 1
                    break
                item[2] -= 1
                if not item[2]:
                    self.failures.remove(item)
                return item[3]
        reply = self._answer(request)
        if target == "create" and self.lose_reply:
            self.lose_reply = False
            return fixture.VendorTransportError("sent", "timeout")
        return reply


class RunPodWorld(_HttpWorld):
    raw_fields = frozenset(RUNPOD_RAW)
    absent_id = "nosuchpod"

    def __init__(self, operator_limits: OperatorLimits, settings: RunPodSettings | None = None):
        self.settings = settings or RunPodSettings()
        super().__init__(operator_limits)
        self.rate = 0.69

    def _open(self):
        return RunPodAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=self.transport,
            limits=self.limits,
            clock=self.clock.now,
        )

    def spec(self, **changes: Any) -> LaunchSpec:
        return spec(RUNPOD_GPU, **changes)

    @staticmethod
    def _target(request: VendorHttpRequest) -> str:
        if request.method == "GET":
            return "read"
        if request.method == "DELETE":
            return "delete"
        return "stop" if request.path.endswith("/action") else "create"

    def _answer(self, request: VendorHttpRequest):
        path = request.path
        if path == "/v2/account":
            return json_reply(200, {"id": "user_1", "email": None})
        if path == "/v2/catalog/gpus":
            row = runpod_gpu(price={"secure": self.rate, "community": self.rate})
            return json_reply(200, {"gpus": [row, runpod_gpu(id="small", name="small", memory=6)]})
        if path == "/v2/catalog/datacenters":
            return json_reply(200, runpod_data_centers())
        if path == "/v2/pods" and request.method == "GET":
            return json_reply(200, runpod_list(*self.workloads.values()))
        if path == "/v2/pods":
            return json_reply(201, self._create(request.json_body))
        pod_id = path.split("/")[3]
        pod = self.workloads.get(pod_id)
        if pod is None:
            return problem(404)
        if request.method == "DELETE":
            del self.workloads[pod_id]
            return VendorHttpResponse(204, {}, b"")
        if path.endswith("/action"):
            if pod["status"] in ("EXITED", "ERROR"):
                return problem(409)
            pod.update(status="EXITED", stopAt=None)
        return json_reply(200, pod)

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        pod_id = f"pod{len(self.workloads) + 1}"
        self.workloads[pod_id] = runpod_pod(
            id=pod_id,
            name=body["name"],
            status="PROVISIONING",
            env=dict(body["env"]) | {"JUPYTER_PASSWORD": LEAK_TOKEN},
            cost=self.rate if self.launched_rate is ... else self.launched_rate,
            stopAt=body["stopAt"],
        )
        return self.workloads[pod_id]

    def add_duplicate(self, workload_name: str) -> str:
        self.workloads["dup1"] = runpod_pod(id="dup1", name=workload_name)
        return "dup1"

    def set_state(self, external_id: str, label: str) -> None:
        self.workloads[external_id]["status"] = label

    def set_exit(self, external_id: str, code: int | None) -> None:
        pod = self.workloads[external_id]
        pod.update(status="EXITED", stopAt=None)
        pod["restarts"] = pod["restarts"] | {"lastExitCode": code}


class VastWorld(_HttpWorld):
    raw_fields = frozenset(VAST_RAW)
    absent_id = "999999"

    def __init__(self, operator_limits: OperatorLimits, settings: VastSettings | None = None):
        self.settings = settings or VastSettings()
        super().__init__(operator_limits)
        self.rate = 0.412

    def _open(self):
        return VastAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=self.transport,
            limits=self.limits,
            clock=self.clock.now,
        )

    def spec(self, **changes: Any) -> LaunchSpec:
        return spec("RTX_4090", **changes)

    @staticmethod
    def _target(request: VendorHttpRequest) -> str:
        if not request.mutating:
            return "read"
        if request.method == "DELETE":
            return "delete"
        return "create" if "/asks/" in request.path else "stop"

    def _answer(self, request: VendorHttpRequest):
        path = request.path
        if path == "/api/v0/bundles":
            return json_reply(200, {"offers": [vast_offer(dph_total=self.rate)]})
        if path == "/api/v1/instances":
            rows = list(self.workloads.values())
            for column, rule in json.loads(dict(request.query).get("select_filters", "{}")).items():
                rows = [row for row in rows if row[column] == rule["eq"]]
            return json_reply(200, vast_list(*rows))
        if re.fullmatch(r"/api/v0/asks/7001/", path):
            contract = 501 + len(self.workloads)
            body = request.json_body
            self.workloads[str(contract)] = vast_instance(
                id=contract,
                label=body["label"],
                extra_env=[body["env"]],
                actual_status=None,
                dph_total=self.rate if self.launched_rate is ... else self.launched_rate,
            )
            return json_reply(200, {"success": True, "new_contract": contract})
        contract = path.rsplit("/", 1)[-1]
        row = self.workloads.get(contract)
        if request.method == "GET":
            return json_reply(200, {"instances": row})
        if row is None:
            return json_reply(404, {"success": False, "error": "no_such_instance", "msg": "x"})
        if request.method == "DELETE":
            del self.workloads[contract]
        else:
            row.update(actual_status="exited", intended_status="stopped")
        return json_reply(200, {"success": True})

    def add_duplicate(self, workload_name: str) -> str:
        self.workloads["888"] = vast_instance(id=888, label=workload_name)
        return "888"

    def set_state(self, external_id: str, label: str) -> None:
        actual, intended = label.split("/")
        self.workloads[external_id].update(
            actual_status=None if actual == "null" else actual, intended_status=intended
        )

    def set_exit(self, external_id: str, code: int | None) -> None:
        self.workloads[external_id].update(actual_status="exited")


class LambdaWorld(_HttpWorld):
    raw_fields = frozenset(LAMBDA_RAW)
    absent_id = "nosuchinstance"

    def __init__(self, operator_limits: OperatorLimits, settings: LambdaSettings | None = None):
        self.settings = settings or LambdaSettings(ssh_key_names=["team-key"])
        super().__init__(operator_limits)
        self.rate = 75

    def _open(self):
        return LambdaAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=self.transport,
            limits=self.limits,
            clock=self.clock.now,
        )

    def spec(self, **changes: Any) -> LaunchSpec:
        return spec(LAMBDA_GPU, **changes)

    @staticmethod
    def _cents(rate: Any) -> Any:
        """The vendor lists whole cents; anything unreadable is passed on as it is."""
        found = parse_rate_usd(rate)
        return rate if found is None else math.ceil(found * 100)

    def set_rate(self, rate: Any) -> None:
        self.rate = self._cents(rate)

    def set_launched_rate(self, rate: Any) -> None:
        self.launched_rate = self._cents(rate)

    @staticmethod
    def _target(request: VendorHttpRequest) -> str:
        targets = {
            "launch_instance": "create",
            "stop_instance": "stop",
            "terminate_instance": "delete",
        }
        return targets.get(request.operation, "read")

    def _answer(self, request: VendorHttpRequest):
        path = request.path.removeprefix("/api/v1/")
        if path == "instance-types":
            kind = lambda_kind(price_cents_per_hour=self.rate)
            return json_reply(200, lambda_types((kind, ("us-east-1",))))
        if path == "instances":
            return json_reply(200, lambda_list(*self.workloads.values()))
        if path == "instance-operations/launch":
            body = request.json_body
            instance_id = f"inst{len(self.workloads) + 1}"
            rate = self.rate if self.launched_rate is ... else self.launched_rate
            self.workloads[instance_id] = lambda_instance(
                id=instance_id,
                name=body["name"],
                user_data=body["user_data"],
                instance_type=lambda_kind(price_cents_per_hour=rate),
                first_healthy=utc_text(self.clock.now()),
            )
            return json_reply(200, {"data": {"instance_ids": [instance_id]}})
        if path == "instance-operations/terminate":
            (instance_id,) = request.json_body["instance_ids"]
            row = self.workloads.get(instance_id)
            if row is None:
                return lambda_error(404, "global/object-does-not-exist")
            # A terminated machine stays readable for a while. How long is not documented; here
            # it is until it is terminated once more.
            if row["status"] == "terminated":
                del self.workloads[instance_id]
            row["status"] = "terminated"
            return json_reply(200, {"data": {"terminated_instances": [row]}})
        row = self.workloads.get(path.removeprefix("instances/"))
        if row is None:
            return lambda_error(404, "global/object-does-not-exist")
        return json_reply(200, {"data": row})

    def add_duplicate(self, workload_name: str) -> str:
        self.workloads["dup1"] = lambda_instance(id="dup1", name=workload_name)
        return "dup1"

    def set_state(self, external_id: str, label: str) -> None:
        self.workloads[external_id]["status"] = label

    def set_exit(self, external_id: str, code: int | None) -> None:
        """The container ends; the machine stays active and the vendor says nothing."""


class FakeModalClient:
    """Modal in memory, behind the adapter's own client protocol."""

    def __init__(self, clock: ManualClock):
        self.clock = clock
        self.sandboxes: dict[str, dict[str, Any]] = {}
        self.requests: list[RecordedRequest] = []
        self.payloads: list[dict[str, Any]] = []
        self.failures: list[list[Any]] = []
        self.launched_rate: Any = ...
        self.lose_reply = False

    def _call(self, operation: str, body: Any, *targets: str) -> Any:
        """Record the call; apply a scripted failure, or return None."""
        mutating = targets != ("read",)
        request = VendorHttpRequest(
            "POST", f"/{operation}", json_body=body, operation=operation, mutating=mutating
        )
        self.requests.append(
            RecordedRequest(
                request.method, request.path, (), operation, mutating, request.digest(), True
            )
        )
        for item in self.failures:
            if item[0] not in targets:
                continue
            if item[1]:
                item[1] -= 1
                return None
            item[2] -= 1
            if not item[2]:
                self.failures.remove(item)
            failure = item[3]
            if failure.transport is not None:
                raise fixture.VendorTransportError(failure.transport.phase, failure.transport.cls)
            if failure.status >= 300:
                raise ModalClientError(
                    failure.status, retry_after=failure.headers.get("retry-after")
                )
            return failure.body.decode()  # not what the protocol promises
        return None

    def _known(self, external_id: str) -> dict[str, Any]:
        if external_id not in self.sandboxes:
            raise ModalClientError(404)
        return self.sandboxes[external_id]

    def check_auth(self):
        return self._call("check_auth", None, "read") or {"authenticated": True}

    def list_sandboxes(self, workload_name: str):
        return self._call("list_sandboxes", workload_name, "read") or [
            dict(row)
            for row in self.sandboxes.values()
            if row["name"] == workload_name and row["finished_at"] is None
        ]

    def create_sandbox(self, payload):
        self.payloads.append(payload)
        if (reply := self._call("create_sandbox", payload, "create")) is not None:
            return reply
        tags = payload["tags"]
        sandbox_id = f"sb-{len(self.sandboxes) + 1}"
        rate = tags["tessera-rate-usd-per-hour"]
        self.sandboxes[sandbox_id] = modal_sandbox(
            sandbox_id=sandbox_id,
            name=payload["name"],
            state="created",
            created_at=tags["tessera-created"],
            deadline_at=tags["tessera-deadline"],
            hourly_rate_usd=rate if self.launched_rate is ... else self.launched_rate,
            env=payload["env"],
        )
        if self.lose_reply:
            self.lose_reply = False
            raise fixture.VendorTransportError("sent", "timeout")
        return {"sandbox_id": sandbox_id}

    def read_sandbox(self, external_id: str):
        return self._call("read_sandbox", external_id, "read") or dict(self._known(external_id))

    def terminate_sandbox(self, external_id: str):
        reply = self._call("terminate_sandbox", external_id, "stop", "delete")
        if reply is not None:
            return reply
        row = self._known(external_id)
        # The first request starts the shutdown. Here the second one completes it, so that no
        # test has to wait.
        if row["state"] == "terminating":
            self.finish(external_id, "user_terminated", 137)
        elif row["finished_at"] is None:
            row["state"] = "terminating"
        return {"sandbox_id": external_id}

    def finish(self, external_id: str, reason: str | None, code: int | None) -> None:
        self.sandboxes[external_id].update(
            state="terminated",
            termination_reason=reason,
            exit_code=code,
            finished_at=utc_text(self.clock.now()),
        )


class ModalWorld:
    credential_value = MODAL_CREDENTIAL
    raw_fields = frozenset(MODAL_RAW)
    absent_id = "sb-absent"

    def __init__(self, operator_limits: OperatorLimits, settings: ModalSettings | None = None):
        self.limits = operator_limits
        self.clock = ManualClock()
        self.sink = MemoryReceiptSink()
        self.client = FakeModalClient(self.clock)
        self.gpu = MODAL_GPU
        self.adapter = self._open(settings)

    def _open(self, settings: ModalSettings | None):
        return ModalAdapter.open(
            settings=settings,
            credential=VendorCredential(MODAL_CREDENTIAL, source="synthetic"),
            limits=self.limits,
            clock=self.clock.now,
            client=self.client,
        )

    @property
    def requests(self):
        return self.client.requests

    def spec(self, **changes: Any) -> LaunchSpec:
        return spec(self.gpu, **changes)

    def set_rate(self, rate: Any) -> None:
        """The vendor has no price API, so a readable rate is an operator's, and an unreadable
        one is a GPU type without a listed price."""
        if parse_rate_usd(rate) is None:
            self.gpu = "UNLISTED"
        else:
            self.adapter = self._open(ModalSettings(gpu_rates_usd_per_hour={MODAL_GPU: rate}))

    def set_launched_rate(self, rate: Any) -> None:
        self.client.launched_rate = rate

    def lose_next_create_reply(self) -> None:
        self.client.lose_reply = True

    def fail_next(
        self, target: str, failure: ScriptedFailure, *, after: int = 0, times: int = 1
    ) -> None:
        self.client.failures.append([target, after, times, failure])

    def add_duplicate(self, workload_name: str) -> str:
        self.client.sandboxes["sb-dup"] = modal_sandbox(sandbox_id="sb-dup", name=workload_name)
        return "sb-dup"

    def set_state(self, external_id: str, label: str) -> None:
        self.client.sandboxes[external_id].update(state=label)

    def set_exit(self, external_id: str, code: int | None) -> None:
        reason = "user_terminated" if code is None else "failed" if code else "exited"
        self.client.finish(external_id, reason, code)


class FakeWorld:
    credential_value = CREDENTIAL
    raw_fields = frozenset(fixture.FAKE_RAW_FIELDS)
    absent_id = "fake-999"

    def __init__(self, operator_limits: OperatorLimits):
        self.limits = operator_limits
        self.clock = ManualClock()
        self.sink = MemoryReceiptSink()
        self.adapter = fixture.FakeComputeVendor.open(
            settings=None,
            credential=credential(),
            transport=None,
            limits=operator_limits,
            clock=self.clock.now,
        )

    @property
    def requests(self):
        return self.adapter.requests

    def spec(self, **changes: Any) -> LaunchSpec:
        return spec(fixture.FAKE_GPU_ID, **changes)

    def set_rate(self, rate: Any) -> None:
        self.adapter.hourly_rate = rate

    def set_launched_rate(self, rate: Any) -> None:
        self.adapter.rate_after_create = "unreadable" if rate is None else rate

    def lose_next_create_reply(self) -> None:
        self.adapter.lose_next_create_reply = True

    def fail_next(self, target, failure, *, after=0, times=1) -> None:
        for _ in range(times):
            self.adapter.fail_next(target, failure, after=after)

    def add_duplicate(self, workload_name: str) -> str:
        return self.adapter.add_duplicate(workload_name)

    def set_state(self, external_id: str, label: str) -> None:
        self.adapter.set_status(external_id, label)

    def set_exit(self, external_id: str, code: int | None) -> None:
        self.adapter.exit(code, external_id)


class FakeHarness:
    vendor_id = "fake"
    lifecycle = {
        "queued": "pending",
        "booting": "provisioning",
        "running": "running",
        "stopping": "stopping",
        "exited": "exited",
        "failed": "failed",
        "preempted": "interrupted",
        "deleted": "terminated",
        "sideways": "unknown",
    }

    def world(self, **changes: Any) -> FakeWorld:
        return FakeWorld(limits(**changes))


class RunPodHarness:
    vendor_id = "runpod"
    lifecycle = {
        "PROVISIONING": "provisioning",
        "STARTING": "provisioning",
        "RUNNING": "running",
        "EXITED": "exited",
        "ERROR": "failed",
        "TERMINATED": "terminated",
        "MIGRATING": "unknown",
    }

    def world(self, **changes: Any) -> RunPodWorld:
        return RunPodWorld(limits(**changes))


class VastHarness:
    vendor_id = "vast"
    lifecycle = {
        "null/running": "provisioning",
        "loading/running": "provisioning",
        "created/running": "provisioning",
        "scheduling/running": "provisioning",
        "running/running": "running",
        "stopping/stopped": "stopping",
        "exited/stopped": "exited",
        "stopped/stopped": "exited",
        "exited/running": "exited",
        "offline/running": "failed",
        "unknown/running": "unknown",
        "Rebooting now/running": "unknown",
    }

    def world(self, **changes: Any) -> VastWorld:
        defaults = {"reserve_cents": 25, "allow_caller_watchdog_deadline": True}
        return VastWorld(limits(**(defaults | changes)))


class ModalHarness:
    vendor_id = "modal"
    lifecycle = {
        "pending": "provisioning",
        "created": "provisioning",
        "creating": "provisioning",
        "scheduled": "provisioning",
        "provisioning": "provisioning",
        "starting": "provisioning",
        "ready": "running",
        "running": "running",
        "stopping": "stopping",
        "terminating": "stopping",
        "exited": "exited",
        "completed": "exited",
        "terminated": "terminated",
        "failed": "failed",
        "error": "failed",
        "unknown": "unknown",
        "Hibernating now": "unknown",
    }

    def world(self, **changes: Any) -> ModalWorld:
        return ModalWorld(limits(**changes))


class LambdaHarness:
    vendor_id = "lambda"
    lifecycle = {
        "booting": "provisioning",
        "active": "running",
        "unhealthy": "failed",
        "terminating": "stopping",
        "terminated": "terminated",
        "preempted": "unknown",
        "Rebuilding now": "unknown",
    }

    def world(self, **changes: Any) -> LambdaWorld:
        return LambdaWorld(limits(**({"allow_caller_watchdog_deadline": True} | changes)))


HARNESSES = (FakeHarness(), RunPodHarness(), VastHarness(), ModalHarness(), LambdaHarness())
