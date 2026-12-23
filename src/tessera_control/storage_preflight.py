"""Preflight for a bucket profile: an opt-in, bounded network probe (``tessera storage preflight``).

Not part of ``deploy-check`` (which is offline), default pytest or CI against anything but the
local stand-in. It writes one synthetic 1 KiB random canary under
``<prefix>/v1/_preflight/<64 hex>`` and walks the operations platform storage relies on:

``head_bucket`` -> ``head_absent`` (must be 404) -> ``put_create_only`` -> ``head`` (size,
sha256 metadata round trip, ETag) -> ``get_hashed`` -> ``put_again`` (must be refused 412)
-> ``delete`` -> ``head_after_delete`` (404); with ``presign``: a presigned PUT, HEAD, GET and
DELETE at a 60 s expiry; then ``binding`` (``check_binding``: for R2 no probe is sent and
``public`` is null, "not verifiable through the S3 API").

The ``extended`` probe (what the command runs) adds what stage outputs depend on: ``range`` (a
GET with a Range header) and ``list`` (the canary is listed with its size) after
``get_hashed``, and after ``head_after_delete`` a second canary sent as two parts through the
publisher's own multipart path: ``multipart_put`` -> ``multipart_head`` (size, sha256) ->
``multipart_get`` (hashed) -> ``multipart_delete`` (then 404). Its first part has the
provider's minimum part size, 5 MiB.

At most 12 requests for an R2 profile, 22 extended (two binding probes more on other
providers), no retries, and the canaries are deleted in ``finally`` whatever step failed. Each
step is reported as ``{step, ok, status, code}`` with ``code`` from the closed S3 error
vocabulary (``s3_errors``): never a host, bucket, key, credential, signature or presigned URL.
On a versioned bucket a delete only writes a marker: the delete step then carries
``finding: delete_marker`` and the report ``versions_retained``.

**The record.** An extended probe that passed is recorded in
``<state>/storage-preflight/<name>.json`` (0600, no private detail), where ``<name>`` is the
first 32 hex digits of the sha256 of the profile id, with a digest of the profile's settings;
any failed probe removes the record. Stage-output placement to a real
bucket needs it (``preflight_recorded``). The digest binds the record to those settings and to
the kind of target, so changing the profile, or having passed against a stand-in only, does
not count. It does not see a new secret behind the same credential name.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from .project_artifacts import ProjectArtifactStorageError
from .s3_compatible import put_stream
from .storage_backends import BackendRegistry
from .storage_refs import StorageRefError

CANARY_BYTES = 1024
PRESIGN_SECONDS = 60
#: The second part of the multipart canary (the first has the provider's minimum part size).
LAST_PART_BYTES = 1024
RANGE = (16, 47)
RECORDS = "storage-preflight"
RECORD_VERSION = 1
PUBLIC_UNVERIFIABLE = "not verifiable through the S3 API"


class _Steps:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def ok(self, step: str, status: int | None = None, **extra: Any) -> None:
        self.items.append({"step": step, "ok": True, "status": status, "code": None, **extra})

    def fail(self, step: str, status: int | None, code: str | None, **extra: Any) -> None:
        self.items.append({"step": step, "ok": False, "status": status, "code": code, **extra})

    def fail_error(self, step: str, error: Exception) -> None:
        status = getattr(error, "status", None)
        code = getattr(error, "s3_code", None)
        if code is None:
            kind = getattr(error, "kind", None)
            code = kind if kind in ("transport", "integrity", "lock") else None
        self.fail(step, status, code)


class _Stop(Exception):
    pass


def _check(steps: _Steps, step: str, condition: bool, status: int | None, code: str) -> None:
    if condition:
        steps.ok(step, status)
        return
    steps.fail(step, status, code)
    raise _Stop


# -- the record of a passing probe ---------------------------------------------------------------


def _stand_in(registry: BackendRegistry, profile_id: str) -> str | None:
    """What replaces the profile's real endpoint in this registry, or None. Both seams are
    constructor-only: ``storage-backends.json`` cannot select them."""
    loopback = registry._loopback.get(profile_id)
    if loopback:
        return "loopback"
    return "transport" if registry._transport is not None else None


def targets_stand_in(registry: BackendRegistry, profile_id: str) -> bool:
    return _stand_in(registry, profile_id) is not None


def _record_path(state_dir: Path, profile_id: str) -> Path:
    name = hashlib.sha256(profile_id.encode()).hexdigest()[:32]
    return Path(state_dir) / RECORDS / f"{name}.json"


def _settings_digest(registry: BackendRegistry, profile_id: str) -> str:
    """Over the profile as configured (defaults left out) and the kind of target."""
    settings = registry.profile(profile_id).model_dump(mode="json", exclude_defaults=True)
    document = [settings, _stand_in(registry, profile_id) or "configured-endpoint"]
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def preflight_recorded(registry: BackendRegistry, profile_id: str) -> bool:
    """A passing extended probe of the profile's current settings is on record. Reads one
    local file; an absent, unreadable or other record is no."""
    try:
        record = json.loads(_record_path(registry.state_dir, profile_id).read_text("utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(record, dict)
        and record.get("version") == RECORD_VERSION
        and record.get("profile_id") == profile_id
        and record.get("settings_sha256") == _settings_digest(registry, profile_id)
    )


def _record(registry: BackendRegistry, profile_id: str, steps: list[dict[str, Any]]) -> bool:
    from .storage_retention import _write_receipt

    path = _record_path(registry.state_dir, profile_id)
    record = {
        "kind": "storage_preflight",
        "passed_at": datetime.now(UTC).isoformat(),
        "profile_id": profile_id,
        "settings_sha256": _settings_digest(registry, profile_id),
        "steps": [item["step"] for item in steps],
        "version": RECORD_VERSION,
    }
    try:
        _write_receipt(path.parent, path.name, record)
    except OSError:
        return False
    return True


# -- the probe -----------------------------------------------------------------------------------


@dataclass
class _Canary:
    key: str
    written: bool = False
    removed: bool = False
    upload_id: str | None = None  # a multipart upload that may still be open


def _canary(backend: Any) -> _Canary:
    token = hashlib.sha256(os.urandom(32)).hexdigest()
    return _Canary(
        "/".join([*([backend.prefix] if backend.prefix else []), "v1", "_preflight", token])
    )


def _clean_up(client: Any, canary: _Canary) -> bool:
    """Whether nothing of the canary is left (one attempt per leftover)."""
    clean = True
    if canary.upload_id is not None:
        try:
            client.abort_multipart(canary.key, canary.upload_id)  # already gone: accepted
        except ProjectArtifactStorageError:
            clean = False
    if canary.written and not canary.removed:
        try:
            client.delete(canary.key)
        except ProjectArtifactStorageError:
            clean = False
    return clean


def _delete_step(client: Any, steps: _Steps, step: str, key: str) -> None:
    deleted = client.delete_info(key)
    if deleted.existed and deleted.delete_marker:
        steps.ok(step, 204, finding="delete_marker")
    else:
        _check(steps, step, deleted.existed, 204, "not_deleted")


def _range_and_list(client: Any, steps: _Steps, key: str, canary: bytes, at: list[str]) -> None:
    at[0] = "range"
    piece = client.get_range(key, *RANGE)
    _check(steps, at[0], piece == canary[RANGE[0] : RANGE[1] + 1], 206, "range_mismatch")
    at[0] = "list"
    listed = dict(client.list_objects(key))
    _check(steps, at[0], listed == {key: len(canary)}, 200, "listing_mismatch")


def _multipart(backend: Any, steps: _Steps, canary: _Canary, at: list[str]) -> None:
    """Two parts through ``put_stream``, the path every large output takes."""
    client = backend.client
    part_size = max(backend.min_part_size, LAST_PART_BYTES)
    content = os.urandom(part_size + LAST_PART_BYTES)
    digest = hashlib.sha256(content).hexdigest()

    def created(upload_id: str) -> None:
        canary.upload_id = upload_id

    at[0] = "multipart_put"
    canary.written = True  # a lost reply may hide a completed object
    put_stream(
        client,
        canary.key,
        io.BytesIO(content),
        sha256=digest,
        size=len(content),
        part_size=part_size,
        min_part_size=backend.min_part_size,
        on_create=created,
    )
    canary.upload_id = None
    steps.ok(at[0], 200)
    at[0] = "multipart_head"
    info = client.head(canary.key)
    if info is None:
        _check(steps, at[0], False, 404, "NoSuchKey")
    elif info.size != len(content):
        _check(steps, at[0], False, 200, "size_mismatch")
    else:
        _check(steps, at[0], info.sha256 == digest, 200, "sha256_metadata_missing")
    at[0] = "multipart_get"
    client.read_to(canary.key, _Discard(), expected_sha256=digest, expected_size=len(content))
    steps.ok(at[0], 200)
    at[0] = "multipart_delete"
    deleted = client.delete_info(canary.key)
    canary.removed = client.head(canary.key) is None
    if not deleted.existed or not canary.removed:
        _check(steps, at[0], False, None, "object_still_present")
    steps.ok(at[0], 204, **({"finding": "delete_marker"} if deleted.delete_marker else {}))


class _Discard:
    def write(self, data: bytes) -> int:
        return len(data)


def run_preflight(
    registry: BackendRegistry, profile_id: str, *, presign: bool = False, extended: bool = False
) -> dict:
    """Run the probe against ``profile_id`` (see the module docstring). Only an ``extended``
    run that passed is recorded (``recorded``); a failed one of either kind removes the
    record."""
    profile = registry.profile(profile_id)  # an unknown profile is refused before any request
    backend = registry.backend(profile_id)
    client = backend.client
    small, large = _canary(backend), _canary(backend)
    key = small.key
    canary = os.urandom(CANARY_BYTES)
    digest = hashlib.sha256(canary).hexdigest()
    steps = _Steps()
    at = [""]  # the step in progress, for the helpers' errors
    binding = None
    clean = False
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
            small.written = etag is not None
            _check(steps, current, small.written, 200, "PreconditionFailed")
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
            if extended:
                current = ""
                _range_and_list(client, steps, key, canary, at)
            current = "put_again"
            again = client.put(key, canary, sha256=digest, create_only=True)
            _check(steps, current, again is None, 412, "create_only_not_enforced")
            current = "delete"
            _delete_step(client, steps, current, key)
            current = "head_after_delete"
            small.removed = client.head(key) is None
            _check(steps, current, small.removed, 404, "object_still_present")
            if extended:
                current = ""
                _multipart(backend, steps, large, at)
            if presign:
                current = "presigned_put"
                small.removed = False  # a presigned PUT may land before a failure
                _presigned(client, steps, key, canary, digest)
                small.removed = True
        except _Stop:
            pass
        except (ProjectArtifactStorageError, StorageRefError) as error:
            steps.fail_error(current or at[0], error)
        if all(item["ok"] for item in steps.items):
            try:
                binding = registry.check_binding(profile_id)
                steps.ok("binding")
            except (ProjectArtifactStorageError, StorageRefError) as error:
                binding = {"profile_id": profile_id, "error_kind": getattr(error, "kind", None)}
                steps.fail("binding", getattr(error, "status", None), getattr(error, "code", None))
    finally:
        clean = all([_clean_up(client, small), _clean_up(client, large)])
    if binding is not None and binding.get("public", False) is None:
        binding = {**binding, "public_note": PUBLIC_UNVERIFIABLE}
    failed = next((item["step"] for item in steps.items if not item["ok"]), None)
    result = {
        "binding": binding,
        "canary_removed": clean,
        "failed_step": failed,
        "ok": failed is None,
        "presign": presign,
        "profile_id": profile_id,
        "provider_label": profile.provider_label,
        "steps": steps.items,
    }
    if any(item.get("finding") == "delete_marker" for item in steps.items):
        result["versions_retained"] = True
    if failed is not None:
        _record_path(registry.state_dir, profile_id).unlink(missing_ok=True)
    if extended:
        result["recorded"] = failed is None and _record(registry, profile_id, steps.items)
    return result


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


__all__ = [
    "CANARY_BYTES",
    "PRESIGN_SECONDS",
    "PUBLIC_UNVERIFIABLE",
    "preflight_recorded",
    "run_preflight",
    "targets_stand_in",
]
