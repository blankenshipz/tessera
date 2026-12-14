"""Helpers: a state directory with ``storage-backends.json`` pointing at FakeS3."""

from __future__ import annotations

import json
from pathlib import Path

from fake_r2 import S3_BUCKET, S3_HOST, S3_KEY_ID, S3_REGION, S3_SECRET, FakeS3

from tessera_control.research_data_config import write_private
from tessera_control.storage_backends import BackendRegistry
from tessera_control.store import initialize_state

SECRET_VALUES = (S3_KEY_ID, S3_SECRET)
PRIVATE_DETAILS = (S3_HOST, S3_BUCKET, "b2-uploader-key-id", "b2-uploader-secret")


def profile(**over) -> dict:
    base = {
        "backend_kind": "s3-compatible-v1",
        "provider_label": "backblaze-b2",
        "cloud": "backblaze",
        "region": S3_REGION,
        "endpoint_host": S3_HOST,
        "bucket": S3_BUCKET,
        "prefix": "garage",
        "audience": "private",
        "lock": {"mode": "governance", "retain_days": 365},
        "part_size_mib": 5,
        "credentials": {
            "access_key_id": "credential-ref:b2-uploader-key-id",
            "secret_access_key": "credential-ref:b2-uploader-secret",
        },
    }
    base.update(over)
    return base


def backends_config(**profiles) -> dict:
    profiles = profiles or {"b2-private-primary": profile()}
    first = next(iter(profiles))
    return {
        "version": 1,
        "profiles": profiles,
        "placement": {
            "dated_record": first,
            "dated_licensed": first,
            "dated_cut": first,
            "artifact_large": first,
        },
    }


def write_backends(state: Path, config: dict | None = None, *, secrets: bool = True) -> None:
    write_private(state / "storage-backends.json", json.dumps(config or backends_config()))
    if secrets:
        directory = state / "storage-backend-secrets"
        directory.mkdir(mode=0o700, exist_ok=True)
        write_private(directory / "b2-uploader-key-id", S3_KEY_ID + "\n")
        write_private(directory / "b2-uploader-secret", S3_SECRET + "\n")


def platform_state(tmp_path: Path, config: dict | None = None) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    write_backends(state, config)
    return state


def registry(state: Path, fake: FakeS3, *, min_part_size: int = 1) -> BackendRegistry:
    return BackendRegistry(state, transport=fake.transport(), min_part_size=min_part_size)
