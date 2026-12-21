"""Preflight for a bucket profile: an opt-in, bounded network probe (``tessera storage preflight``).

Not part of ``deploy-check`` (which is offline), default pytest or CI against anything but the
local stand-in. It writes one synthetic 1 KiB random canary under
``<prefix>/v1/_preflight/<64 hex>`` and walks the operations platform storage relies on:

``head_bucket`` -> ``head_absent`` (must be 404) -> ``put_create_only`` -> ``head`` (size,
sha256 metadata round trip, ETag) -> ``get_hashed`` -> ``put_again`` (must be refused 412)
-> ``delete`` -> ``head_after_delete`` (404); with ``presign``: a presigned PUT, HEAD, GET and
DELETE at a 60 s expiry; then ``binding`` (``check_binding``: for R2 no probe is sent and
``public`` is null, "not verifiable through the S3 API").

At most 12 requests for an R2 profile (two binding probes more on other providers), no
retries, and the canary is deleted in ``finally`` whatever step failed. Each step is
reported as ``{step, ok, status, code}`` with ``code`` from the closed S3 error vocabulary
(``s3_errors``): never a host, bucket, key, credential, signature or presigned URL.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

import httpx

from .project_artifacts import ProjectArtifactStorageError
from .storage_backends import BackendRegistry
from .storage_refs import StorageRefError

CANARY_BYTES = 1024
PRESIGN_SECONDS = 60
PUBLIC_UNVERIFIABLE = "not verifiable through the S3 API"


class _Steps:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def ok(self, step: str, status: int | None = None) -> None:
        self.items.append({"step": step, "ok": True, "status": status, "code": None})

    def fail(self, step: str, status: int | None, code: str | None, **extra: Any) -> None:
        self.items.append({"step": step, "ok": False, "status": status, "code": code, **extra})

    def fail_error(self, step: str, error: Exception) -> None:
        status = getattr(error, "status", None)
        code = getattr(error, "s3_code", None)
        if code is None:
            kind = getattr(error, "kind", None)
            code = kind if kind in ("transport", "integrity") else None
        self.fail(step, status, code)


class _Stop(Exception):
    pass


def _check(steps: _Steps, step: str, condition: bool, status: int | None, code: str) -> None:
    if condition:
        steps.ok(step, status)
        return
    steps.fail(step, status, code)
    raise _Stop


def run_preflight(registry: BackendRegistry, profile_id: str, *, presign: bool = False) -> dict:
    """Run the probe against ``profile_id`` (see the module docstring)."""
    profile = registry.profile(profile_id)  # an unknown profile is refused before any request
    backend = registry.backend(profile_id)
    client = backend.client
    token = hashlib.sha256(os.urandom(32)).hexdigest()
    key = "/".join([*([backend.prefix] if backend.prefix else []), "v1", "_preflight", token])
    canary = os.urandom(CANARY_BYTES)
    digest = hashlib.sha256(canary).hexdigest()
    steps = _Steps()
    written = False
    removed = False
    try:
        try:
            current = "head_bucket"
            bucket_found = client.head_bucket()  # False only on 404; other statuses raise
            _check(steps, current, bucket_found, 200 if bucket_found else 404, "NoSuchBucket")
            current = "head_absent"
            try:
                info = client.head(key)
            except ProjectArtifactStorageError as error:
                if getattr(error, "status", None) == 403:
                    steps.fail(
                        current, 403, getattr(error, "s3_code", None), finding="head_absent_not_404"
                    )
                    raise _Stop from None
                raise
            _check(steps, current, info is None, 404, "object_present")
            current = "put_create_only"
            etag = client.put(key, canary, sha256=digest, create_only=True)
            written = etag is not None
            _check(steps, current, written, 200, "PreconditionFailed")
            current = "head"
            info = client.head(key)
            if info is None:
                _check(steps, current, False, 404, "NoSuchKey")
            elif info.size != CANARY_BYTES:
                _check(steps, current, False, 200, "size_mismatch")
            elif info.sha256 != digest:
                _check(steps, current, False, 200, "sha256_metadata_missing")
            else:
                _check(steps, current, bool(info.etag), 200, "etag_missing")
            current = "get_hashed"
            _check(steps, current, client.get(key, expected_sha256=digest) == canary, 200, "")
            current = "put_again"
            again = client.put(key, canary, sha256=digest, create_only=True)
            _check(steps, current, again is None, 412, "create_only_not_enforced")
            current = "delete"
            _check(steps, current, client.delete(key), 204, "not_deleted")
            current = "head_after_delete"
            gone = client.head(key) is None
            removed = gone
            _check(steps, current, gone, 404, "object_still_present")
            if presign:
                current = "presigned_put"
                written, removed = True, False  # a presigned PUT may land before a failure
                _presigned(client, steps, key, canary, digest)
                removed = True
        except _Stop:
            pass
        except (ProjectArtifactStorageError, StorageRefError) as error:
            steps.fail_error(current, error)
        if all(item["ok"] for item in steps.items):
            try:
                binding = registry.check_binding(profile_id)
                steps.ok("binding")
            except (ProjectArtifactStorageError, StorageRefError) as error:
                binding = {"profile_id": profile_id, "error_kind": getattr(error, "kind", None)}
                steps.fail("binding", getattr(error, "status", None), getattr(error, "code", None))
        else:
            binding = None
    finally:
        if written and not removed:
            try:
                removed = client.delete(key) or True
            except ProjectArtifactStorageError:
                removed = False
    if binding is not None and binding.get("public", False) is None:
        binding = {**binding, "public_note": PUBLIC_UNVERIFIABLE}
    failed = next((item["step"] for item in steps.items if not item["ok"]), None)
    return {
        "binding": binding,
        "canary_removed": (not written) or removed,
        "failed_step": failed,
        "ok": failed is None,
        "presign": presign,
        "profile_id": profile_id,
        "provider_label": profile.provider_label,
        "steps": steps.items,
    }


def _presigned(client, steps: _Steps, key: str, canary: bytes, digest: str) -> None:
    """Presigned PUT, HEAD, GET and DELETE at a 60 s expiry. The URL is handed to the HTTP
    client only; an error reports its type name, never the URL."""
    http = client._http  # same transport and timeouts as the signed client
    plan = [
        ("presigned_put", "PUT", (200,)),
        ("presigned_head", "HEAD", (200,)),
        ("presigned_get", "GET", (200,)),
        ("presigned_delete", "DELETE", (200, 204)),
    ]
    for step, method, accepted in plan:
        try:  # a signing refusal is reported against this step, not presigned_put
            url = client.presigned_preflight_url(method, key, expires=PRESIGN_SECONDS)
        except ProjectArtifactStorageError:
            url = None
        if url is None:
            steps.fail(step, None, "presign_refused")
            raise _Stop
        try:
            response = http.request(
                method, url.reveal(), content=canary if method == "PUT" else None
            )
        except httpx.HTTPError as error:
            steps.fail(step, None, "transport", error_type=type(error).__name__)
            raise _Stop from None
        status = response.status_code
        if status not in accepted:
            from .s3_errors import error_code

            steps.fail(step, status, error_code(response.content[:65537]))
            raise _Stop
        if method == "HEAD" and response.headers.get("content-length") != str(len(canary)):
            steps.fail(step, status, "size_mismatch")
            raise _Stop
        if method == "GET" and hashlib.sha256(response.content).hexdigest() != digest:
            steps.fail(step, status, "sha256_mismatch")
            raise _Stop
        steps.ok(step, status)


__all__ = ["CANARY_BYTES", "PRESIGN_SECONDS", "PUBLIC_UNVERIFIABLE", "run_preflight"]
