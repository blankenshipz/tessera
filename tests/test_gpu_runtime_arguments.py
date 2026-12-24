"""The ``docker-gpu-v1`` container profile: its exact arguments, whose choice each one is, and
the inspection a created container must pass before it may start.

Fakes only: no Docker and no GPU. The one thing fakes cannot show, the ``DeviceRequests`` shape
a real daemon reports, is checked against a fixture recorded on a GPU host by
``scripts/gpu_runtime_live_check.py``; without that file the check is skipped, never assumed.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_campaign_models_v2 import _spec2, _stage2
from test_sandbox_egress_control import BASE_SPEC, POLICY

from tessera_control import campaign_provider_worker as worker
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.campaign_providers import get_provider
from tessera_control.models import ExecutionSpec
from tessera_worker import gpu_profile as gpu
from tessera_worker.cpu import CpuError, CpuOperation, DockerCpuAdapter, GpuContainerRefused

# Written by scripts/gpu_runtime_live_check.py (its DEFAULT_FIXTURE); keep the two equal.
RECORDED = Path(__file__).parent / "fixtures" / "gpu_docker_inspect.json"
IMAGE = "python@sha256:" + "a" * 64
OP, PLAN = "b" * 32, "c" * 64
GIB = 1024**3
LAB = "gpu-lab"
MOUNTS = (("bind", "/srv/inputs/tessera-input-1", "/inputs", False),)


def _profile(tmp_path, **over) -> gpu.GpuProfile:
    values = {
        "gpu_devices": ("GPU-a", "GPU-b", "GPU-c"),
        "cpus": 8,
        "memory_bytes": 32 * GIB,
        "pids_limit": 512,
        "shm_bytes": 8 * GIB,
        "work_tmpfs_bytes": 4 * GIB,
        "reservation_directory": tmp_path / "gpu-reservations",
    }
    return gpu.GpuProfile(**(values | over))


def _operation(*devices: str, **over) -> CpuOperation:
    values = {
        "memory_bytes": 32 * GIB,
        "scratch_bytes": 4 * GIB,
        "runtime": gpu.GPU_RUNTIME,
        "gpu_count": len(devices),
        "gpu_devices": devices,
        "stage_seed": 7,
    }
    return CpuOperation(OP, IMAGE, ("python", "-c", "print(1)"), PLAN, 10, **(values | over))


def _adapter(tmp_path, run=None, **over) -> DockerCpuAdapter:
    values = {"gpu_profile": _profile(tmp_path)}
    return DockerCpuAdapter(frozenset({IMAGE}), run or _no_docker, **(values | over))


def _no_docker(argv):
    raise AssertionError(f"Docker must not be called: {argv}")


def _vector(*, environment, cpus, memory, pids, gpu_options, scratch) -> list[str]:
    return [
        *("create", "--pull", "never", "--restart", "no", "--no-healthcheck"),
        *("--name", f"tessera-op-{OP}"),
        *("--label", f"tessera.operation={OP}", "--label", f"tessera.plan={PLAN}"),
        *("--network", "none"),
        *environment,
        "--read-only",
        *("--cpus", cpus, "--memory", memory, "--memory-swap", memory, "--pids-limit", pids),
        *gpu_options,
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges=true"),
        *("--user", "65532:65532", "--workdir", "/work"),
        *("--tmpfs", f"/work:rw,noexec,nosuid,nodev,size={scratch},mode=1777"),
        *("--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=2"),
        *("--entrypoint", "python", IMAGE, "-c", "print(1)"),
    ]


# -- the argument vector ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("devices", "value"),
    [
        (("GPU-a",), "device=GPU-a"),
        # Docker reads the value as CSV, so two devices carry their own literal quotes.
        (("GPU-a", "GPU-b"), '"device=GPU-a,GPU-b"'),
    ],
)
def test_the_exact_argument_vector(tmp_path, devices, value):
    assert _adapter(tmp_path).create_arguments(_operation(*devices)) == _vector(
        environment=[
            *("--env", "PYTHONHASHSEED=0"),
            *("--env", "CUBLAS_WORKSPACE_CONFIG=:4096:8"),
            *("--env", "NVIDIA_DRIVER_CAPABILITIES=compute,utility"),
            *("--env", "TESSERA_STAGE_SEED=7"),
        ],
        cpus="8",
        memory="34359738368",
        pids="512",
        gpu_options=["--shm-size", "8589934592", "--gpus", value],
        scratch="4294967296",
    )


def test_a_stage_without_a_registered_seed_gets_seed_zero(tmp_path):
    arguments = _adapter(tmp_path).create_arguments(_operation("GPU-a", stage_seed=0))
    assert "TESSERA_STAGE_SEED=0" in arguments
    assert arguments.count("--env") == 4


@pytest.mark.parametrize("configured", [False, True])
def test_docker_cpu_v1_arguments_are_unchanged(tmp_path, configured):
    """With or without an operator GPU profile on the same worker."""
    adapter = _adapter(tmp_path, **({} if configured else {"gpu_profile": None}))
    operation = CpuOperation(OP, IMAGE, ("python", "-c", "print(1)"), PLAN, 10)
    assert adapter.create_arguments(operation) == _vector(
        environment=[],
        cpus="1",
        memory="268435456",
        pids="64",
        gpu_options=[],
        scratch="16777216",
    )


# -- devices are the operator's -----------------------------------------------------------------


def test_only_allowlisted_devices_reach_docker(tmp_path):
    with pytest.raises(CpuError, match="allowlist"):
        _adapter(tmp_path).create_arguments(_operation("GPU-z"))
    with pytest.raises(CpuError, match=gpu.GPU_RUNTIME_NOT_CONFIGURED):
        _adapter(tmp_path, gpu_profile=None).create_arguments(_operation("GPU-a"))
    with pytest.raises(CpuError, match="GPU profile"):
        _adapter(tmp_path).create_arguments(_operation("GPU-a", memory_bytes=16 * GIB))


@pytest.mark.parametrize(
    "devices", [("all",), ("0",), ("GPU-a,GPU-b",), ('GPU-a"',), ("GPU-a", "GPU-a"), ()]
)
def test_an_operation_names_whole_distinct_gpus_only(devices):
    with pytest.raises(ValueError):
        _operation(*devices)


def test_reservations_hand_out_allowlisted_present_devices_once(tmp_path):
    present = {
        uuid: {"uuid": uuid, "model": "Test GPU", "driver": "1.0"}
        for uuid in ("GPU-z", "GPU-b", "GPU-a")  # GPU-c is allowlisted but not in the host
    }
    adapter = _adapter(tmp_path, gpu_inventory=lambda: present)
    expiry = datetime.now(UTC) + timedelta(hours=1)

    def reserved(operation_id, count):
        return [row["uuid"] for row in adapter.reserve_gpus(operation_id, count, expiry)]

    assert reserved("1" * 32, 1) == ["GPU-a"]
    assert reserved("1" * 32, 1) == ["GPU-a"]  # the same operation, the same device
    assert reserved("2" * 32, 1) == ["GPU-b"]
    with pytest.raises(CpuError, match=gpu.GPU_DEVICES_UNAVAILABLE):
        reserved("3" * 32, 1)
    adapter.release_gpus("1" * 32)
    assert reserved("3" * 32, 1) == ["GPU-a"]


# -- the operator's profile file ----------------------------------------------------------------

SECRET = "do-not-echo-this-value"


def _profile_document(tmp_path, **over) -> dict:
    return _profile(tmp_path).model_dump(mode="json") | over


def _profile_file(tmp_path, document, mode=0o600) -> Path:
    path = tmp_path / "gpu-profile.json"
    path.write_bytes(document if isinstance(document, bytes) else json.dumps(document).encode())
    path.chmod(mode)  # explicit, so the umask does not matter
    return path


def _profile_refusal(path) -> str:
    with pytest.raises(gpu.GpuProfileError) as refused:
        gpu.load_gpu_profile(path)
    assert SECRET not in str(refused.value)
    return str(refused.value)


def test_a_private_profile_file_loads(tmp_path):
    path = _profile_file(tmp_path, _profile_document(tmp_path))
    assert gpu.load_gpu_profile(path) == _profile(tmp_path)


def test_a_symlinked_profile_file_is_refused(tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(_profile_file(tmp_path, _profile_document(tmp_path)))
    assert "unavailable" in _profile_refusal(link)


@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_a_profile_file_others_can_write_is_refused(tmp_path, mode):
    path = _profile_file(tmp_path, _profile_document(tmp_path, note=SECRET), mode)
    assert "not private" in _profile_refusal(path)


def test_an_oversized_profile_file_is_refused(tmp_path):
    """Padding keeps the document valid, so only its size can refuse it."""
    document = json.dumps(_profile_document(tmp_path)).encode()
    at_bound = _profile_file(tmp_path, document.ljust(64 * 1024))
    assert gpu.load_gpu_profile(at_bound) == _profile(tmp_path)
    over_bound = _profile_file(tmp_path, document.ljust(64 * 1024 + 1))
    assert "exceeds its bound" in _profile_refusal(over_bound)


@pytest.mark.parametrize(
    ("over", "where"),
    [({"privileged": SECRET}, "privileged"), ({"gpu_devices": [SECRET]}, "gpu_devices")],
)
def test_an_invalid_profile_file_is_refused_without_its_values(tmp_path, over, where):
    """An unknown key or a bad value: the message says where, never what."""
    path = _profile_file(tmp_path, _profile_document(tmp_path, **over))
    assert f"invalid at {where}" in _profile_refusal(path)


# -- the reservation directory ------------------------------------------------------------------


def test_a_new_reservation_directory_is_private(tmp_path):
    directory = tmp_path / "gpu-reservations"
    gpu.GpuReservations(directory)
    assert directory.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("mode", [0o750, 0o701, 0o500])
def test_a_reservation_directory_that_is_not_0700_is_refused(tmp_path, mode):
    directory = tmp_path / "gpu-reservations"
    directory.mkdir()
    directory.chmod(mode)
    with pytest.raises(gpu.GpuProfileError, match="0700"):
        gpu.GpuReservations(directory)


def test_a_symlinked_reservation_directory_is_refused(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    target.chmod(0o700)
    link = tmp_path / "gpu-reservations"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(gpu.GpuProfileError, match="0700"):
        gpu.GpuReservations(link)
    assert list(target.iterdir()) == []


# -- a reservation its holder left behind -------------------------------------------------------

HOLDER, NEXT = "1" * 32, "2" * 32


def _state_reply(status, running):
    body = json.dumps([{"State": {"Status": status, "Running": running}}])
    return lambda argv: subprocess.CompletedProcess(argv, 0, body, "")


def _failed_reply(stderr):
    return lambda argv: subprocess.CompletedProcess(argv, 1, "", stderr)


def _docker_raises(argv):
    raise CpuError("Docker did not answer.")


class HeldGpu:
    """One GPU that ``HOLDER`` reserved until ``expires_in`` from now."""

    def __init__(self, tmp_path, reply, expires_in) -> None:
        self.reply = reply
        self.inspected: list[list[str]] = []
        self.adapter = _adapter(
            tmp_path,
            self._run,
            gpu_profile=_profile(tmp_path, gpu_devices=("GPU-a",)),
            gpu_inventory=lambda: {
                "GPU-a": {"uuid": "GPU-a", "model": "Test GPU", "driver": "1.0"}
            },
        )
        self.reserve(HOLDER, expires_in)

    def _run(self, argv):
        self.inspected.append(list(argv))
        return self.reply(argv)

    def reserve(self, operation_id, expires_in=timedelta(hours=1)) -> list[str]:
        rows = self.adapter.reserve_gpus(operation_id, 1, datetime.now(UTC) + expires_in)
        return [row["uuid"] for row in rows]

    def assert_kept(self) -> None:
        with pytest.raises(CpuError, match=gpu.GPU_DEVICES_UNAVAILABLE):
            self.reserve(NEXT)
        assert self.reserve(HOLDER) == ["GPU-a"]


EXPIRED = timedelta(hours=-1)
INSPECT_HOLDER = ["inspect", "--type", "container", f"tessera-op-{HOLDER}"]


@pytest.mark.parametrize(
    "reply",
    [
        _state_reply("exited", False),
        _state_reply("dead", False),
        _state_reply("created", False),
        _failed_reply("Error: No such container: tessera-op"),
    ],
    ids=["exited", "dead", "never-started", "absent"],
)
def test_an_expired_reservation_of_a_stopped_holder_is_reclaimed(tmp_path, reply):
    held = HeldGpu(tmp_path, reply, EXPIRED)
    assert held.reserve(NEXT) == ["GPU-a"]
    assert held.inspected == [INSPECT_HOLDER]
    # The device is now the new operation's, so the old holder cannot get it back.
    with pytest.raises(CpuError, match=gpu.GPU_DEVICES_UNAVAILABLE):
        held.reserve(HOLDER)


@pytest.mark.parametrize("status", ["running", "paused", "restarting"])
def test_an_expired_reservation_of_a_live_holder_is_kept(tmp_path, status):
    held = HeldGpu(tmp_path, _state_reply(status, True), EXPIRED)
    held.assert_kept()
    assert held.inspected == [INSPECT_HOLDER]


def test_an_unexpired_reservation_of_a_stopped_holder_is_kept(tmp_path):
    held = HeldGpu(tmp_path, _state_reply("exited", False), timedelta(hours=1))
    held.assert_kept()


@pytest.mark.parametrize(
    "reply",
    [
        _docker_raises,
        _failed_reply("Cannot connect to the Docker daemon"),
        lambda argv: subprocess.CompletedProcess(argv, 0, "not json", ""),
        lambda argv: subprocess.CompletedProcess(argv, 0, "[]", ""),
        lambda argv: subprocess.CompletedProcess(argv, 0, "[{}]", ""),
    ],
    ids=["raises", "daemon-down", "not-json", "empty", "no-state"],
)
def test_an_expired_reservation_is_kept_when_docker_cannot_tell(tmp_path, reply):
    held = HeldGpu(tmp_path, reply, EXPIRED)
    held.assert_kept()
    assert held.inspected == [INSPECT_HOLDER]


def test_a_reservation_expires_exactly_at_its_expiry(tmp_path):
    store = gpu.GpuReservations(tmp_path / "gpu-reservations")
    expiry = datetime(2026, 1, 1, tzinfo=UTC)

    def reserve(operation_id, now):
        return store.reserve(
            operation_id,
            1,
            ("GPU-a",),
            expires_at=expiry,
            now=now,
            stopped=lambda holder: holder == HOLDER,
        )

    assert reserve(HOLDER, expiry - timedelta(hours=1)) == ("GPU-a",)
    with pytest.raises(gpu.GpuProfileError, match=gpu.GPU_DEVICES_UNAVAILABLE):
        reserve(NEXT, expiry - timedelta(microseconds=1))
    assert reserve(NEXT, expiry) == ("GPU-a",)


def test_a_holder_whose_device_left_the_allowlist_is_refused(tmp_path):
    """It is not moved to another free GPU: that is not the one it attested."""
    present = {
        uuid: {"uuid": uuid, "model": "Test GPU", "driver": "1.0"} for uuid in ("GPU-a", "GPU-b")
    }
    expiry = datetime.now(UTC) + timedelta(hours=1)

    def reserve(allowed, operation_id):
        adapter = _adapter(
            tmp_path,
            gpu_profile=_profile(tmp_path, gpu_devices=allowed),
            gpu_inventory=lambda: present,
        )
        return [row["uuid"] for row in adapter.reserve_gpus(operation_id, 1, expiry)]

    assert reserve(("GPU-a", "GPU-b"), HOLDER) == ["GPU-a"]
    with pytest.raises(CpuError, match=f"{gpu.GPU_DEVICES_UNAVAILABLE}.*allowlist"):
        reserve(("GPU-b",), HOLDER)
    assert reserve(("GPU-b",), NEXT) == ["GPU-b"]  # the refusal took nothing


# -- what a spec may say ------------------------------------------------------------------------


def _gpu_spec(**over) -> dict:
    return BASE_SPEC | {"runtime": "docker-gpu-v1", "gpu_count": 2} | over


@pytest.mark.parametrize(
    "extra",
    [
        {"gpu_devices": ["GPU-a"]},
        {"devices": ["GPU-a"]},
        {"env": {"NVIDIA_VISIBLE_DEVICES": "all"}},
        {"environment": {"A": "1"}},
    ],
)
def test_an_execution_spec_cannot_name_a_device_or_set_the_environment(extra):
    ExecutionSpec.model_validate(_gpu_spec())
    with pytest.raises(ValidationError):
        ExecutionSpec.model_validate(_gpu_spec(**extra))


def test_an_execution_spec_needs_gpu_count_for_docker_gpu_v1_only():
    with pytest.raises(ValidationError, match="requires gpu_count"):
        ExecutionSpec.model_validate(_gpu_spec(gpu_count=None))
    for lone in ({"gpu_count": 1}, {"stage_seed": 1}):
        with pytest.raises(ValidationError, match="need the docker-gpu-v1 runtime"):
            ExecutionSpec.model_validate(BASE_SPEC | lone)
    # Absent fields leave no trace, so every existing plan digest stands.
    dumped = ExecutionSpec.model_validate(BASE_SPEC).model_dump(mode="json")
    assert not {"runtime", "gpu_count", "stage_seed"} & set(dumped)


def _register_lab() -> None:
    worker.register_from_config(
        {
            "self_hosted": [
                {"id": LAB, "worker_principal_id": "worker-1", "runtimes": ["docker-gpu-v1"]}
            ]
        }
    )


def _gpu_stage(**over) -> dict:
    return _stage2("a", **({"provider": LAB, "runtime": "docker-gpu-v1", "gpu_count": 2} | over))


def test_a_campaign_stage_needs_gpu_count_for_docker_gpu_v1_only():
    _register_lab()
    stage = normalize(parse_spec(_spec2(_gpu_stage()))).stage("a")
    built = get_provider(LAB).execution_spec(stage, "d" * 64)
    assert built["runtime"] == "docker-gpu-v1" and built["gpu_count"] == 2
    assert "stage_seed" not in built
    with pytest.raises(ValidationError, match="requires gpu_count"):
        parse_spec(_spec2(_gpu_stage(gpu_count=None)))
    with pytest.raises(ValidationError, match="gpu_count is only for runtime"):
        parse_spec(_spec2(_stage2("a", gpu_count=1)))


def test_a_campaign_stage_cannot_name_a_device_or_set_the_environment():
    _register_lab()
    with pytest.raises(ValidationError, match="gpu_devices"):
        parse_spec(_spec2(_gpu_stage(gpu_devices=["GPU-a"])))
    with pytest.raises(ValueError, match="env is not supported"):
        parse_spec(_spec2(_gpu_stage(env={"CUDA_VISIBLE_DEVICES": "0"})))


def test_an_egress_profile_is_refused_at_every_layer():
    _register_lab()
    with pytest.raises(ValidationError, match="gpu_stage_requires_no_network"):
        parse_spec(_spec2(_gpu_stage(egress=POLICY)))
    with pytest.raises(ValidationError, match="gpu_stage_requires_no_network"):
        ExecutionSpec.model_validate(_gpu_spec(egress=POLICY))
    with pytest.raises(ValueError, match="gpu_stage_requires_no_network"):
        _operation("GPU-a", network_profile="allowlist-proxy-v1", egress=POLICY)


# -- the inspection before a start --------------------------------------------------------------


def _info(devices=("GPU-a",), mounts=()) -> dict:
    """A synthetic ``docker inspect`` reply for a correctly created container."""
    return {
        "Id": "container-1",
        "Config": {
            "Labels": {"tessera.operation": OP, "tessera.plan": PLAN},
            "User": "65532:65532",
            "Image": IMAGE,
        },
        "State": {"Status": "created", "Running": False, "ExitCode": 0},
        "HostConfig": {
            "Privileged": False,
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Devices": [],
            "CapAdd": None,
            "PortBindings": {},
            "PidMode": "",
            "IpcMode": "private",
            "UsernsMode": "",
            "Runtime": "runc",
            "SecurityOpt": ["no-new-privileges=true"],
            "CapDrop": ["ALL"],
            "DeviceCgroupRules": None,
            "Memory": 32 * GIB,
            "Tmpfs": {"/work": f"rw,noexec,nosuid,nodev,size={4 * GIB},mode=1777"},
            "DeviceRequests": [
                {
                    "Driver": "",
                    "Count": 0,
                    "DeviceIDs": list(devices),
                    "Capabilities": [["gpu"]],
                    "Options": {},
                }
            ],
        },
        "Mounts": [
            {"Type": kind, "Source": source, "Destination": destination, "RW": writable}
            for kind, source, destination, writable in mounts
        ],
    }


def _expected(devices=("GPU-a",), mounts=MOUNTS) -> gpu.ExpectedContainer:
    return gpu.ExpectedContainer(
        devices=devices,
        mounts=mounts,
        image=IMAGE,
        user="65532:65532",
        memory_bytes=32 * GIB,
        work_tmpfs_bytes=4 * GIB,
    )


def _config(**values):
    return lambda info: info["Config"].update(values)


def _host(**values):
    return lambda info: info["HostConfig"].update(values)


def _request(**values):
    return lambda info: info["HostConfig"]["DeviceRequests"][0].update(values)


EXTRA_MOUNT = {"Type": "bind", "Source": "/", "Destination": "/host", "RW": True}
MUTATIONS = {
    "privileged": _host(Privileged=True),
    "extra-device": _host(
        Devices=[{"PathOnHost": "/dev/sda", "PathInContainer": "/dev/sda"}],
    ),
    "network-bridge": _host(NetworkMode="bridge"),
    "cap-add": _host(CapAdd=["SYS_ADMIN"]),
    "extra-mount": lambda info: info["Mounts"].append(dict(EXTRA_MOUNT)),
    "writable-root": _host(ReadonlyRootfs=False),
    "host-pid": _host(PidMode="host"),
    "another-containers-pid": _host(PidMode="container:" + "e" * 64),
    "pid-missing": lambda info: info["HostConfig"].pop("PidMode"),
    "host-ipc": _host(IpcMode="host"),
    "another-containers-ipc": _host(IpcMode="container:" + "e" * 64),
    "ipc-missing": lambda info: info["HostConfig"].pop("IpcMode"),
    "host-userns": _host(UsernsMode="host"),
    "nvidia-runtime": _host(Runtime="nvidia"),
    "runtime-missing": lambda info: info["HostConfig"].pop("Runtime"),
    "security-opt-none": _host(SecurityOpt=None),
    "security-opt-unconfined": _host(
        SecurityOpt=["no-new-privileges=true", "seccomp=unconfined"],
    ),
    "cap-drop-none": _host(CapDrop=None),
    "cap-drop-one": _host(CapDrop=["NET_RAW"]),
    "device-cgroup-rule": _host(DeviceCgroupRules=["c 195:* rmw"]),
    "device-cgroup-rules-missing": lambda info: info["HostConfig"].pop("DeviceCgroupRules"),
    "memory-unlimited": _host(Memory=0),
    "memory-larger": _host(Memory=64 * GIB),
    "tmpfs-none": _host(Tmpfs=None),
    "tmpfs-exec": _host(Tmpfs={"/work": f"rw,nosuid,nodev,size={4 * GIB},mode=1777"}),
    "tmpfs-extra": lambda info: info["HostConfig"]["Tmpfs"].update({"/scratch": "rw"}),
    "root-user": _config(User="0:0"),
    "image-user": _config(User=""),
    "other-image": _config(Image="python@sha256:" + "f" * 64),
    "image-by-tag": _config(Image="python:3"),
    "published-port": _host(PortBindings={"80/tcp": [{"HostPort": "80"}]}),
    "requests-missing": lambda info: info["HostConfig"].pop("DeviceRequests"),
    "requests-null": _host(DeviceRequests=None),
    "requests-empty": _host(DeviceRequests=[]),
    "requests-other-gpu": _request(DeviceIDs=["GPU-other"]),
    "requests-all-gpus": _request(Count=-1, DeviceIDs=None),
    "requests-more-capabilities": _request(Capabilities=[["gpu", "graphics"]]),
    "requests-twice": lambda info: info["HostConfig"]["DeviceRequests"].append(
        copy.deepcopy(info["HostConfig"]["DeviceRequests"][0])
    ),
    "no-host-config": lambda info: info.pop("HostConfig"),
}


def _violates(info, expected, mutate) -> None:
    changed = copy.deepcopy(info)
    mutate(changed)
    with pytest.raises(gpu.GpuProfileViolation, match="^gpu_profile_violation: "):
        gpu.verify_inspect(changed, expected)


@pytest.mark.parametrize("name", MUTATIONS)
def test_a_container_that_differs_from_the_profile_is_a_violation(name):
    info = _info(mounts=MOUNTS)
    gpu.verify_inspect(info, _expected())
    _violates(info, _expected(), MUTATIONS[name])


def test_a_reply_without_config_is_a_violation():
    _violates(_info(mounts=MOUNTS), _expected(), lambda info: info.pop("Config"))


def test_a_missing_or_writable_input_mount_is_a_violation():
    info = _info(mounts=MOUNTS)
    _violates(info, _expected(), lambda value: value["Mounts"].clear())
    _violates(info, _expected(), lambda value: value["Mounts"][0].update(RW=True))


def test_the_expected_container_is_the_operations_and_the_profiles(tmp_path):
    adapter, operation = _adapter(tmp_path), _operation("GPU-a")
    expected = adapter.expected_gpu_container(operation, adapter.create_arguments(operation))
    assert expected == _expected(mounts=())


def test_the_recorded_host_inspect_passes_and_its_mutations_do_not():
    if not RECORDED.exists():
        pytest.skip(
            f"no recorded GPU host fixture at {RECORDED.relative_to(RECORDED.parents[2])}: run "
            "scripts/gpu_runtime_live_check.py on the operator's GPU host to record it"
        )
    fixture = gpu.load_inspect_fixture(RECORDED)
    gpu.verify_inspect(fixture.info, fixture.expected)
    for mutate in MUTATIONS.values():
        _violates(fixture.info, fixture.expected, mutate)


class GpuDocker:
    """A daemon that creates the right container unless ``mutate`` says otherwise."""

    def __init__(self, mutate=None) -> None:
        self.mutate = mutate
        self.state = "absent"
        self.calls: list[str] = []

    def __call__(self, argv):
        self.calls.append(argv[0])
        if argv[0] == "inspect":
            if self.state == "absent":
                return subprocess.CompletedProcess(argv, 1, "", "No such container")
            info = _info()
            info["State"].update(Status=self.state, Running=self.state == "running")
            if self.mutate is not None:
                self.mutate(info)
            return subprocess.CompletedProcess(argv, 0, json.dumps([info]), "")
        self.state = {"create": "created", "start": "running", "rm": "absent"}[argv[0]]
        return subprocess.CompletedProcess(argv, 0, "container-1", "")


def test_a_matching_container_is_created_and_started(tmp_path):
    docker = GpuDocker()
    adapter = _adapter(tmp_path, docker)
    assert adapter.prepare(_operation("GPU-a")).state == "created"
    assert adapter.start(_operation("GPU-a")).state == "running"
    assert docker.calls.count("start") == 1 and "rm" not in docker.calls


@pytest.mark.parametrize("name", MUTATIONS)
def test_a_violating_container_is_removed_and_never_started(tmp_path, name):
    docker = GpuDocker(MUTATIONS[name])
    with pytest.raises(GpuContainerRefused, match="gpu_profile_violation") as refused:
        _adapter(tmp_path, docker).prepare(_operation("GPU-a"))
    assert refused.value.code == "gpu_profile_violation"
    assert refused.value.launch_error == "container_create_failed"
    assert docker.state == "absent" and "start" not in docker.calls


def test_a_container_changed_between_create_and_start_is_never_started(tmp_path):
    docker = GpuDocker()
    adapter = _adapter(tmp_path, docker)
    adapter.prepare(_operation("GPU-a"))
    docker.mutate = MUTATIONS["privileged"]
    with pytest.raises(GpuContainerRefused):
        adapter.start(_operation("GPU-a"))
    assert docker.state == "absent" and "start" not in docker.calls


def test_the_reserved_devices_are_the_ones_inspected(tmp_path):
    """A container holding GPU-a is refused for an operation that reserved GPU-b."""
    docker = GpuDocker()
    other = dataclasses.replace(_operation("GPU-a"), gpu_devices=("GPU-b",))
    with pytest.raises(GpuContainerRefused, match="DeviceRequests"):
        _adapter(tmp_path, docker).prepare(other)
    assert "start" not in docker.calls
