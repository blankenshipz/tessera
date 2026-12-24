"""Opt-in live check of the ``docker-gpu-v1`` profile on the operator's own GPU host.

Outside pytest and CI. It runs one synthetic, networkless container through the worker's real
``DockerCpuAdapter``: reserve GPUs from the operator's profile, create, inspect, start, observe
the exit, remove. Inside, ``nvidia-smi`` lists the GPUs, which must be exactly the reserved ones.
Only when all of that passed is the ``docker inspect`` reply recorded as the fixture
``tests/test_gpu_runtime_arguments.py`` reads. A daemon that reports any checked field
differently (``gpu_profile.verify_inspect`` lists them) fails the check and records nothing; the
expected and reported ``DeviceRequests`` are printed either way.

    python scripts/gpu_runtime_live_check.py --run \\
        --profile /etc/tessera/gpu-profile.json --image <repository>@sha256:<digest> --gpu-count 2

Without ``--run`` it only reads the profile and says what it would do. The image must already be
on the host (nothing is pulled) and be one the NVIDIA container toolkit can put ``nvidia-smi``
into. Run it as the worker's user. No control grant, licensed data or paid provider is involved.

The recorded reply holds this host's GPU UUIDs, temporary paths and the image's environment:
read it before committing it.

Exit status: 0 passed, 1 failed, 2 refused before any container.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tessera_worker import gpu_profile as gpu
from tessera_worker.cpu import CpuError, CpuOperation, DockerCpuAdapter
from tessera_worker.inputs import materialize_snapshot

ROOT = Path(__file__).resolve().parents[1]
# Read by tests/test_gpu_runtime_arguments.py (its RECORDED); keep the two equal.
DEFAULT_FIXTURE = ROOT / "tests" / "fixtures" / "gpu_docker_inspect.json"
PROBE = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
IMAGE = re.compile(r"[^\s@]+@sha256:[a-f0-9]{64}")
STAGE_SEED = 7
WAIT_SECONDS = 60


class CheckRefused(Exception):
    """The inputs do not permit this run; no container was created."""


class CheckFailed(Exception):
    """The live run did not show what the profile promises."""


def docker(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *arguments], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CpuError("Docker reply unavailable.") from error


class RecordingDocker:
    """Passes every command to Docker and keeps the last inspection of a created container, so
    a refused shape can still be shown after the adapter has removed the container."""

    def __init__(self) -> None:
        self.created: dict[str, Any] | None = None

    def __call__(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        reply = docker(arguments)
        if arguments[0] == "inspect" and reply.returncode == 0:
            try:
                (info,) = json.loads(reply.stdout)
                if info["State"]["Status"] == "created":
                    self.created = info
            except (KeyError, TypeError, ValueError):
                pass  # the adapter judges a malformed reply itself
        return reply


def stage_input(parent: Path) -> Any:
    """One tiny synthetic snapshot, so the check covers the read-only input mount too."""
    content = b"tessera gpu live check\n"
    manifest = {
        "root": "/synthetic/gpu-live-check",
        "entries": [
            {
                "relative_path": "input.txt",
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "classification": "unclassified",
                "provenance": "imported_unverified",
            }
        ],
        "exclusions": [],
        "total_bytes": len(content),
    }
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    bundle = {
        "receipt": {
            "lease_id": "gpu-live-check",
            "epoch": 1,
            "worker_principal_id": "gpu-live-check",
            "snapshot_id": "gpu-live-check",
            "snapshot_digest": digest,
            "delivery_confirmed": False,
        },
        "snapshot": {
            "id": "gpu-live-check",
            "digest": digest,
            "manifest": manifest,
            "files": [
                {
                    "relative_path": "input.txt",
                    "content_base64": "dGVzc2VyYSBncHUgbGl2ZSBjaGVjawo=",
                }
            ],
        },
    }
    return materialize_snapshot(
        bundle,
        parent,
        expected_snapshot_digest=digest,
        expected_lease_id="gpu-live-check",
        expected_epoch=1,
        expected_worker_id="gpu-live-check",
    )


def show_device_requests(info: dict[str, Any] | None, devices: Sequence[str]) -> None:
    reported = None if info is None else (info.get("HostConfig") or {}).get("DeviceRequests")
    print("DeviceRequests expected:", json.dumps([gpu.device_request(devices)], sort_keys=True))
    print("DeviceRequests reported:", json.dumps(reported, sort_keys=True))


def check_environment(info: dict[str, Any]) -> None:
    present = set((info.get("Config") or {}).get("Env") or ())
    missing = set(gpu.environment_arguments(STAGE_SEED)[1::2]) - present
    if missing:
        raise CheckFailed(f"runtime-owned environment is missing: {sorted(missing)}")


def wait_for_exit(adapter: DockerCpuAdapter, operation: CpuOperation) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        observed = adapter.observe(operation)
        if observed.termination_confirmed:
            break
        if time.monotonic() >= deadline:
            raise CheckFailed(f"the container did not exit within {WAIT_SECONDS} seconds")
        time.sleep(0.5)
    if observed.exit_code != 0:
        logs = docker(["logs", "--tail", "20", operation.container_name])
        raise CheckFailed(f"the probe exited {observed.exit_code}: {logs.stderr[-500:].strip()}")


def check_visible_gpus(operation: CpuOperation) -> None:
    logs = docker(["logs", operation.container_name])
    seen = sorted(line.strip() for line in logs.stdout.splitlines() if line.strip())
    if logs.returncode or seen != sorted(operation.gpu_devices):
        raise CheckFailed(
            f"the container saw GPUs {seen}, not the reserved {sorted(operation.gpu_devices)}"
        )


def remove_container(adapter: DockerCpuAdapter, operation: CpuOperation) -> bool:
    """Remove this check's own container; True once Docker shows that it is gone.

    ``observe`` raises for a container whose ownership labels are not this operation's, so a
    foreign one is never removed."""
    try:
        observed = adapter.observe(operation)
        if observed.container_id is not None:
            docker(["rm", "--force", observed.container_id])
            observed = adapter.observe(operation)
        return observed.state == "absent"
    except CpuError:
        return False


def run(profile: gpu.GpuProfile, image: str, gpu_count: int) -> dict[str, Any]:
    """The live check; returns the fixture document. Always cleans up after itself."""
    recorder = RecordingDocker()
    operation_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="tessera-gpu-live-check-") as directory:
        inputs = Path(directory).resolve() / "inputs"
        inputs.mkdir(mode=0o700)
        adapter = DockerCpuAdapter(
            frozenset({image}), recorder, input_root=inputs, gpu_profile=profile
        )
        staged = stage_input(inputs)
        rows = adapter.reserve_gpus(
            operation_id, gpu_count, datetime.now(UTC) + timedelta(minutes=10)
        )
        operation: CpuOperation | None = None
        try:
            devices = tuple(row["uuid"] for row in rows)
            print("Reserved GPUs:", json.dumps(rows, sort_keys=True))
            operation = CpuOperation(
                operation_id,
                image,
                PROBE,
                hashlib.sha256("\0".join(PROBE).encode()).hexdigest(),
                WAIT_SECONDS,
                input_directory=str(staged.directory),
                input_manifest_json=staged.manifest_json,
                runtime=gpu.GPU_RUNTIME,
                gpu_count=gpu_count,
                gpu_devices=devices,
                stage_seed=STAGE_SEED,
                **adapter.gpu_operation_limits(),
            )
            expected = adapter.expected_gpu_container(
                operation, adapter.create_arguments(operation)
            )
            try:
                # ``prepare`` refuses and removes a container that breaks the profile.
                if adapter.prepare(operation).state != "created":
                    raise CheckFailed("Docker does not show the created container")
            finally:
                show_device_requests(recorder.created, devices)
            info = recorder.created
            if info is None:
                raise CheckFailed("no inspection of the created container was seen")
            gpu.verify_inspect(info, expected)
            check_environment(info)
            adapter.start(operation)
            wait_for_exit(adapter, operation)
            check_visible_gpus(operation)
        finally:
            if operation is None or remove_container(adapter, operation):
                adapter.release_gpus(operation_id)
            else:
                print(
                    f"CLEANUP UNCONFIRMED: inspect container tessera-op-{operation_id}; its GPU "
                    "reservation is kept until it expires and the container is stopped.",
                    file=sys.stderr,
                )
        if not remove_container(adapter, operation):
            raise CheckFailed("the container's removal is unconfirmed")
    version = docker(["version", "--format", "{{.Server.Version}}"])
    return {
        "schema": gpu.FIXTURE_SCHEMA,
        "recorded_at": datetime.now(UTC).isoformat(),
        "docker_server_version": version.stdout.strip() or None,
        "devices": list(expected.devices),
        "mounts": [list(mount) for mount in expected.mounts],
        "image": expected.image,
        "user": expected.user,
        "memory_bytes": expected.memory_bytes,
        "work_tmpfs_bytes": expected.work_tmpfs_bytes,
        "inspect": info,
    }


def write_fixture(path: Path, document: dict[str, Any]) -> None:
    """Publish the complete file at once, then read it back the way the test does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
        fixture = gpu.load_inspect_fixture(temporary)
        gpu.verify_inspect(fixture.info, fixture.expected)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run one governed docker-gpu-v1 container on this host and record its inspect."
    )
    parser.add_argument("--run", action="store_true", help="really start the container")
    parser.add_argument(
        "--profile",
        type=Path,
        default=os.environ.get(gpu.ENV_GPU_PROFILE_FILE),
        help=f"the operator's GPU profile file (default: ${gpu.ENV_GPU_PROFILE_FILE})",
    )
    parser.add_argument("--image", required=True, help="local image pinned as name@sha256:digest")
    parser.add_argument("--gpu-count", type=int, default=1)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--overwrite", action="store_true", help="replace an existing fixture")
    return parser.parse_args(argv)


def check_inputs(options: argparse.Namespace) -> gpu.GpuProfile:
    if options.profile is None:
        raise CheckRefused(f"--profile or {gpu.ENV_GPU_PROFILE_FILE} is required")
    if not IMAGE.fullmatch(options.image):
        raise CheckRefused("--image must be pinned as name@sha256:<64 hex digits>")
    if options.fixture.exists() and not options.overwrite:
        raise CheckRefused(f"{options.fixture} exists; pass --overwrite to replace it")
    try:
        profile = gpu.load_gpu_profile(Path(options.profile))
    except gpu.GpuProfileError as error:
        raise CheckRefused(str(error)) from None
    if not 1 <= options.gpu_count <= min(gpu.MAX_GPU_COUNT, len(profile.gpu_devices)):
        raise CheckRefused("--gpu-count is outside the profile's allowlist")
    return profile


def main(argv: Sequence[str] | None = None) -> int:
    options = parse_arguments(argv)
    try:
        profile = check_inputs(options)
        if not options.run:
            print(
                f"Dry run: would start one container of {options.image} with "
                f"{options.gpu_count} GPU(s) and record {options.fixture}. Pass --run to do it."
            )
            return 0
        if docker(["image", "inspect", options.image]).returncode:
            raise CheckRefused("the image is not on this host; pull it first")
    except (CheckRefused, CpuError) as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2
    try:
        document = run(profile, options.image, options.gpu_count)
        write_fixture(options.fixture, document)
    except (CheckFailed, CpuError, gpu.GpuProfileViolation, OSError, ValueError) as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    print(f"PASSED: container removed, GPUs released; recorded {options.fixture}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
