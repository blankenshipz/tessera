"""The operator's GPU profile for ``docker-gpu-v1`` stages, and the checks that hold it.

A plan states only that a stage runs on ``docker-gpu-v1`` and how many GPUs it needs. Which
devices, how much CPU, memory, shared memory and scratch, and the whole container environment
belong to the worker's operator and come from one private file (``load_gpu_profile``).

Three things live here:

* ``GpuProfile``: the closed operator settings, including the ``gpu_devices`` allowlist;
* ``GpuReservations``: which allowlisted devices are free, shared by every worker process on the
  host, so two stages never get the same GPU;
* ``verify_inspect``: what ``docker inspect`` must show for a created container before it may
  start. It fails closed: a checked field that is missing, unreadable or different is a
  ``gpu_profile_violation``. Its docstring lists the fields it checks; no other is compared.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from . import scratch_limits as limits

GPU_RUNTIME = "docker-gpu-v1"
MAX_GPU_COUNT = 8
MAX_PIDS_LIMIT = 4096
MAX_SEED = 2**63 - 1
GPU_PROFILE_VIOLATION = "gpu_profile_violation"
GPU_STAGE_REQUIRES_NO_NETWORK = "gpu_stage_requires_no_network"
GPU_RUNTIME_NOT_CONFIGURED = "gpu_runtime_not_configured"
GPU_DEVICES_UNAVAILABLE = "gpu_devices_unavailable"
# Names the operator's profile file for a worker started without an explicit setting (the
# grant poller builds one configuration per grant and has no field for it).
ENV_GPU_PROFILE_FILE = "TESSERA_GPU_PROFILE_FILE"
FIXTURE_SCHEMA = "tessera.gpu-docker-inspect-fixture.v1"
_MAX_FILE_BYTES = 64 * 1024
# A whole GPU as nvidia-smi names it. No comma, quote or space: Docker parses ``--gpus`` as CSV.
GPU_UUID_PATTERN = r"^GPU-[A-Za-z0-9-]{1,64}$"
_GPU_UUID = re.compile(GPU_UUID_PATTERN[:-1] + r"\Z")

GpuUuid = Annotated[str, StringConstraints(pattern=GPU_UUID_PATTERN)]


class GpuProfileError(ValueError):
    """The operator's GPU profile is unusable, or its devices cannot be granted."""


class GpuProfileViolation(ValueError):  # noqa: N818 - condition name
    """A created container does not match the GPU profile; it must never start."""

    code = GPU_PROFILE_VIOLATION

    def __init__(self, problem: str) -> None:
        super().__init__(f"{GPU_PROFILE_VIOLATION}: {problem}")
        self.problem = problem


class GpuProfile(BaseModel):
    """Operator settings for every GPU container of this worker; never from a plan."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # The only devices a stage may ever get, in the order they are handed out.
    gpu_devices: Annotated[tuple[GpuUuid, ...], Field(min_length=1, max_length=64)]
    cpus: Annotated[int, Field(ge=1, le=512)]
    memory_bytes: Annotated[int, Field(ge=limits.MIN_MEMORY_BYTES, le=limits.MAX_BYTES)]
    pids_limit: Annotated[int, Field(ge=16, le=MAX_PIDS_LIMIT)]
    shm_bytes: Annotated[int, Field(ge=limits.MIB, le=limits.MAX_BYTES)]
    work_tmpfs_bytes: Annotated[int, Field(ge=limits.MIN_SCRATCH_BYTES, le=limits.MAX_BYTES)]
    # Private 0700 directory of the reservation database, shared by the host's workers.
    reservation_directory: Path

    @model_validator(mode="after")
    def _consistent(self) -> GpuProfile:
        if len(set(self.gpu_devices)) != len(self.gpu_devices):
            raise ValueError("gpu_devices must be unique")
        if not self.reservation_directory.is_absolute():
            raise ValueError("reservation_directory must be an absolute path")
        # Both are memory-backed, so both are charged to the container's memory limit.
        used = self.shm_bytes + self.work_tmpfs_bytes + limits.MEMORY_HEADROOM_BYTES
        if used > self.memory_bytes:
            raise ValueError("shm_bytes and work_tmpfs_bytes need more memory than memory_bytes")
        return self


def load_gpu_profile(path: Path) -> GpuProfile:
    """Read the operator's profile file; any problem raises ``GpuProfileError``.

    The file must be regular (no symlink), owned by the worker user and not writable by group
    or world. Its content is never echoed."""
    path = Path(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o022
            ):
                raise GpuProfileError("GPU profile file is not private operator configuration.")
            raw = source.read(_MAX_FILE_BYTES + 1)
    except OSError as error:
        raise GpuProfileError("GPU profile file is unavailable.") from error
    if len(raw) > _MAX_FILE_BYTES:
        raise GpuProfileError("GPU profile file exceeds its bound.")
    try:
        return GpuProfile.model_validate_json(raw)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "profile"
        raise GpuProfileError(f"GPU profile file is invalid at {where[:80]}.") from None


def valid_devices(devices: Any, count: Any) -> bool:
    """Whether ``devices`` is a tuple of ``count`` distinct whole-GPU UUIDs."""
    return (
        type(count) is int
        and 1 <= count <= MAX_GPU_COUNT
        and isinstance(devices, tuple)
        and len(devices) == count == len(set(devices))
        and all(isinstance(item, str) and _GPU_UUID.fullmatch(item) for item in devices)
    )


# -- container arguments ----------------------------------------------------------------------


def device_arguments(devices: Sequence[str]) -> list[str]:
    """``--gpus`` for exactly these devices.

    Docker reads the value as CSV and no shell is involved, so a list of two or more devices
    carries its own literal double quotes; without them Docker would split it at the comma."""
    value = "device=" + ",".join(devices)
    return ["--gpus", value if len(devices) == 1 else f'"{value}"']


def environment_arguments(stage_seed: int) -> list[str]:
    """The whole runtime-owned environment; a plan can add nothing to it.

    ``stage_seed`` is the seed the approved plan registers (0 when it registers none)."""
    values = {
        "PYTHONHASHSEED": "0",
        "CUBLAS_WORKSPACE_CONFIG": ":4096:8",
        "NVIDIA_DRIVER_CAPABILITIES": "compute,utility",
        "TESSERA_STAGE_SEED": str(stage_seed),
    }
    return [part for name, value in values.items() for part in ("--env", f"{name}={value}")]


# The confinement every GPU container is created with, as ``docker inspect`` repeats it.
SECURITY_OPTIONS = ("no-new-privileges=true",)
CAP_DROP = ("ALL",)
# Docker's stock runtime. A daemon whose default runtime is ``nvidia`` is refused: that runtime
# also hands out the GPUs an image's own environment names, not only the reserved ones.
DOCKER_RUNTIME = "runc"
WORK_DIRECTORY = "/work"


def work_tmpfs_options(size: int) -> str:
    """The options of the ``/work`` tmpfs, the container's only writable scratch."""
    return f"rw,noexec,nosuid,nodev,size={size},mode=1777"


# -- post-create inspection -------------------------------------------------------------------

Mount = tuple[str, str, str, bool]  # type, source, destination, writable


@dataclass(frozen=True)
class ExpectedContainer:
    """What one created container must show: the operation's own values and the profile's."""

    devices: tuple[str, ...]
    mounts: tuple[Mount, ...]
    image: str
    user: str
    memory_bytes: int
    work_tmpfs_bytes: int


def expected_mounts(arguments: Sequence[str]) -> list[Mount]:
    """The mounts the ``--mount`` options of a ``docker create`` argument list ask for."""
    found: list[Mount] = []
    for option, value in zip(arguments, arguments[1:], strict=False):
        if option != "--mount":
            continue
        fields = dict(part.partition("=")[::2] for part in value.split(","))
        found.append((fields["type"], fields["src"], fields["dst"], "readonly" not in fields))
    return found


def device_request(devices: Sequence[str]) -> dict[str, Any]:
    """The one ``HostConfig.DeviceRequests`` entry ``device_arguments`` must produce.

    This is the shape Docker documents for ``--gpus device=...``. It is confirmed only by the
    fixture ``scripts/gpu_runtime_live_check.py`` records on a real GPU host; until then a host
    whose Docker reports another shape is refused, never accepted."""
    return {
        "Driver": "",
        "Count": 0,
        "DeviceIDs": list(devices),
        "Capabilities": [["gpu"]],
        "Options": {},
    }


def verify_inspect(info: Any, expected: ExpectedContainer) -> None:
    """Raise ``GpuProfileViolation`` unless every checked field is what was asked for.

    Checked under ``HostConfig``: ``Privileged``, ``NetworkMode``, ``ReadonlyRootfs``,
    ``Devices``, ``CapAdd``, ``PortBindings``, ``DeviceCgroupRules``, ``PidMode``, ``IpcMode``,
    ``UsernsMode``, ``Runtime``, ``SecurityOpt``, ``CapDrop``, ``Memory``, ``Tmpfs`` and
    ``DeviceRequests``; under ``Config``: ``User`` and ``Image``; and the container's ``Mounts``.
    Not checked, though the create command sets them: CPU, process, swap and shared-memory
    limits, the environment, the command and the log settings."""
    host = info.get("HostConfig") if isinstance(info, Mapping) else None
    if not isinstance(host, Mapping):
        raise GpuProfileViolation("the inspect reply has no HostConfig")
    if host.get("Privileged") is not False:
        raise GpuProfileViolation("the container is privileged")
    if host.get("NetworkMode") != "none":
        raise GpuProfileViolation("the network mode is not none")
    if host.get("ReadonlyRootfs") is not True:
        raise GpuProfileViolation("the root filesystem is writable")
    for name in ("Devices", "CapAdd", "PortBindings", "DeviceCgroupRules"):
        if name not in host or host[name]:
            raise GpuProfileViolation(f"{name} is not empty")
    # An empty mode is the container's own namespace, under the daemon's own user mapping.
    # ``host`` and ``container:<id>`` both share another one.
    for name in ("PidMode", "UsernsMode"):
        if host.get(name) != "":
            raise GpuProfileViolation(f"{name} is not the container's own")
    ipc = host.get("IpcMode")
    if not isinstance(ipc, str) or ipc == "host" or ipc.startswith("container:"):
        raise GpuProfileViolation("IpcMode is not the container's own")
    config = info.get("Config")
    if not isinstance(config, Mapping):
        raise GpuProfileViolation("the inspect reply has no Config")
    for name, shown, wanted in (
        ("Runtime", host.get("Runtime"), DOCKER_RUNTIME),
        ("SecurityOpt", host.get("SecurityOpt"), list(SECURITY_OPTIONS)),
        ("CapDrop", host.get("CapDrop"), list(CAP_DROP)),
        ("Memory", host.get("Memory"), expected.memory_bytes),
        (
            "Tmpfs",
            host.get("Tmpfs"),
            {WORK_DIRECTORY: work_tmpfs_options(expected.work_tmpfs_bytes)},
        ),
        ("Config.User", config.get("User"), expected.user),
        ("Config.Image", config.get("Image"), expected.image),
    ):
        if shown != wanted:
            raise GpuProfileViolation(f"{name} differs from the profile")
    if _mounts(info.get("Mounts")) != sorted(expected.mounts):
        raise GpuProfileViolation("the mounts differ from the expected set")
    if host.get("DeviceRequests") != [device_request(expected.devices)]:
        raise GpuProfileViolation("DeviceRequests differ from the reserved GPUs")


def _mounts(value: Any) -> list[Mount]:
    if value is None:
        return []
    try:
        # The operator-sized ``/work`` tmpfs comes from ``--tmpfs``; an engine that also lists it
        # here lists it once. Any other tmpfs is unexpected.
        work = [m for m in value if m["Type"] == "tmpfs" and m["Destination"] == WORK_DIRECTORY]
        listed = [m for m in value if m not in work] if len(work) == 1 else value
        found = [(m["Type"], m["Source"], m["Destination"], m["RW"]) for m in listed]
    except (KeyError, TypeError):
        raise GpuProfileViolation("the mounts cannot be read") from None
    if any(
        not all(isinstance(part, str) for part in mount[:3]) or type(mount[3]) is not bool
        for mount in found
    ):
        raise GpuProfileViolation("the mounts cannot be read")
    return sorted(found)


@dataclass(frozen=True)
class InspectFixture:
    """One ``docker inspect`` reply recorded on a GPU host, and what was asked for."""

    info: dict[str, Any]
    expected: ExpectedContainer


def load_inspect_fixture(path: Path) -> InspectFixture:
    """The fixture ``scripts/gpu_runtime_live_check.py`` recorded; ValueError when malformed."""
    try:
        document = json.loads(Path(path).read_bytes())
        if document["schema"] != FIXTURE_SCHEMA or not isinstance(document["inspect"], dict):
            raise TypeError
        return InspectFixture(
            document["inspect"],
            ExpectedContainer(
                devices=tuple(document["devices"]),
                mounts=tuple((m[0], m[1], m[2], m[3]) for m in document["mounts"]),
                image=document["image"],
                user=document["user"],
                memory_bytes=document["memory_bytes"],
                work_tmpfs_bytes=document["work_tmpfs_bytes"],
            ),
        )
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError("The recorded GPU inspect fixture is malformed.") from error


# -- the host's GPUs --------------------------------------------------------------------------


def query_gpus() -> dict[str, dict[str, str]]:
    """``{uuid: {"uuid", "model", "driver"}}`` as ``nvidia-smi`` reports the host's GPUs."""
    try:
        reply = subprocess.run(
            ["nvidia-smi", "--query-gpu=uuid,name,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GpuProfileError("The host's GPUs could not be read.") from error
    if reply.returncode:
        raise GpuProfileError("The host's GPUs could not be read.")
    return parse_gpus(reply.stdout)


def parse_gpus(text: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3 or not all(parts) or parts[0] in found:
            raise GpuProfileError("The host's GPU list is malformed.")
        found[parts[0]] = {"uuid": parts[0], "model": parts[1], "driver": parts[2]}
    return found


class GpuReservations:
    """Which operation holds which GPU, for every worker process that shares the directory.

    A reservation is taken before the inputs are attested (the report names the GPUs) and
    released once the container is known to be gone or was never created. One left by a crashed
    worker is reclaimed only when its grant's hard expiry has passed and Docker shows that its
    container is not running."""

    def __init__(self, directory: Path) -> None:
        directory = Path(directory)
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = directory.lstat()
        except OSError as error:
            raise GpuProfileError("The GPU reservation directory is unavailable.") from error
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise GpuProfileError("The GPU reservation directory must be private 0700 custody.")
        self.path = directory / "gpu-reservations.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        # Autocommit: each command below opens its own IMMEDIATE transaction.
        connection = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reservations (
            device TEXT PRIMARY KEY, operation_id TEXT NOT NULL, expires_at TEXT NOT NULL)"""
        )
        return connection

    def reserve(
        self,
        operation_id: str,
        count: int,
        allowed: Sequence[str],
        *,
        expires_at: datetime,
        now: datetime,
        stopped: Callable[[str], bool],
    ) -> tuple[str, ...]:
        """The first ``count`` free devices of ``allowed``; the same ones for a repeated call."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                held = {
                    row[0]: (row[1], row[2])
                    for row in connection.execute("SELECT * FROM reservations")
                }
                own = tuple(d for d in allowed if held.get(d, ("",))[0] == operation_id)
                if any(owner == operation_id for owner, _ in held.values()):
                    if len(own) != count:
                        raise GpuProfileError(
                            f"{GPU_DEVICES_UNAVAILABLE}: the operation's GPU reservation no "
                            "longer matches the operator's allowlist."
                        )
                    return own
                free = []
                for device in allowed:
                    if len(free) == count:
                        break
                    owner = held.get(device)
                    if owner is None or (
                        datetime.fromisoformat(owner[1]) <= now and stopped(owner[0])
                    ):
                        free.append(device)
                if len(free) != count:
                    raise GpuProfileError(
                        f"{GPU_DEVICES_UNAVAILABLE}: {count} free GPUs are needed and "
                        f"{len(free)} are free."
                    )
                connection.executemany(
                    "INSERT OR REPLACE INTO reservations VALUES (?, ?, ?)",
                    [(device, operation_id, expires_at.isoformat()) for device in free],
                )
                return tuple(free)
            finally:
                # A refusal wrote nothing, so committing is right on every path.
                connection.execute("COMMIT")

    def release(self, operation_id: str) -> None:
        with closing(self._connect()) as connection:
            connection.execute("DELETE FROM reservations WHERE operation_id=?", (operation_id,))


__all__ = [
    "CAP_DROP",
    "DOCKER_RUNTIME",
    "ENV_GPU_PROFILE_FILE",
    "FIXTURE_SCHEMA",
    "GPU_DEVICES_UNAVAILABLE",
    "GPU_PROFILE_VIOLATION",
    "GPU_RUNTIME",
    "GPU_RUNTIME_NOT_CONFIGURED",
    "GPU_STAGE_REQUIRES_NO_NETWORK",
    "ExpectedContainer",
    "GpuProfile",
    "GpuProfileError",
    "GpuProfileViolation",
    "GpuReservations",
    "InspectFixture",
    "MAX_GPU_COUNT",
    "MAX_SEED",
    "SECURITY_OPTIONS",
    "device_arguments",
    "device_request",
    "environment_arguments",
    "expected_mounts",
    "load_gpu_profile",
    "load_inspect_fixture",
    "parse_gpus",
    "query_gpus",
    "valid_devices",
    "verify_inspect",
    "work_tmpfs_options",
]
