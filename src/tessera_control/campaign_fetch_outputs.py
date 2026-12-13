"""`tessera campaign fetch-outputs`: copy a campaign's released stage outputs to a directory.

Read-only on the server (ADR 0301). It uses three existing owner GETs and nothing else:
``/campaigns/{id}/outputs`` (the recorded output rows), ``/artifact-manifests/{m}/released``
(the released manifest) and ``/artifact-manifests/{m}/artifacts/{a}/content`` (the bytes). It
never calls ``/preview``.

Every file is checked three ways against the bytes received: the output row's sha256 (the
receipt digest), the released manifest entry's sha256 and the ``X-Tessera-Artifact-Sha256``
header; sizes are checked too. All bytes are first written to temporary names in the target
directories. Only when every file has verified, and no existing different file would be
replaced, are the temporaries renamed into place and ``fetch-manifest.json`` written. Any
mismatch, an unreleased output, an unresolvable or unsafe name, or a listing at the server's
row cap exits non-zero and leaves no partial file behind.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROW_CAP = 1000  # agent_campaign_reads._ROW_CAP: a full page may hide more rows
MANIFEST_NAME = "fetch-manifest.json"
_COMPONENT = re.compile(r"[A-Za-z0-9._+=@,-]{1,255}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TMP_PREFIX = ".tessera-fetch-"


class FetchError(Exception):
    """A refusal; the message is safe to print (no bytes, no credentials)."""


def _components(value: Any, what: str) -> list[str]:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise FetchError(f"unsafe {what}: {value!r}"[:200])
    parts = value.split("/")
    for part in parts:
        if part in {".", ".."} or not _COMPONENT.fullmatch(part):
            raise FetchError(f"unsafe {what}: {value!r}"[:200])
    return parts


def _sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise FetchError(f"{what} is not a sha256")
    return value


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _get_json(transport, path: str) -> dict:
    status, body = transport("GET", path, None, None)
    if not (200 <= status < 300 and isinstance(body, dict)):
        raise FetchError(f"GET {path.split('?')[0]} returned {status}")
    return body


def plan(transport, campaign_id: str, stage: str | None) -> list[dict[str, Any]]:
    """The verified listing: one item per output with its manifest entry; raises FetchError."""
    campaign = quote(campaign_id, safe="")
    listing = _get_json(transport, f"/campaigns/{campaign}/outputs")
    rows = listing.get("outputs")
    if not isinstance(rows, list):
        raise FetchError("outputs listing has no rows")
    if listing.get("truncated") or len(rows) >= ROW_CAP:
        raise FetchError(f"outputs listing is at the {ROW_CAP}-row cap; it may be incomplete")
    if stage is not None:
        rows = [row for row in rows if isinstance(row, dict) and row.get("stage_key") == stage]
    if not rows:
        raise FetchError("no outputs" + (f" for stage {stage!r}" if stage else ""))
    manifests: dict[str, dict] = {}
    items: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise FetchError("malformed outputs row")
        relative = "/".join(
            _components(row.get("stage_key"), "stage key") + _components(row.get("name"), "name")
        )
        sha = _sha(row.get("sha256"), f"{relative} row digest")
        size = row.get("size_bytes")
        manifest_id = row.get("manifest_id")
        if row.get("custody_released") is not True or not isinstance(manifest_id, str):
            raise FetchError(f"{relative} is not custody-released")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise FetchError(f"{relative} has no recorded size")
        if manifest_id not in manifests:
            released = _get_json(
                transport, f"/artifact-manifests/{quote(manifest_id, safe='')}/released"
            )
            manifest = released.get("manifest")
            if not isinstance(manifest, dict) or not isinstance(manifest.get("artifacts"), list):
                raise FetchError(f"released manifest for {relative} is malformed")
            manifests[manifest_id] = manifest
        entries = [
            entry
            for entry in manifests[manifest_id]["artifacts"]
            if isinstance(entry, dict) and entry.get("sha256") == sha
        ]
        if not entries:
            raise FetchError(f"{relative}: released manifest holds no entry with the row digest")
        entry = entries[0]
        if entry.get("size") != size or not isinstance(entry.get("id"), str):
            raise FetchError(f"{relative}: released manifest entry does not match the row")
        if relative in items:
            if items[relative]["sha256"] != sha:
                raise FetchError(f"{relative}: two outputs with different digests")
            continue
        items[relative] = {
            "path": relative,
            "sha256": sha,
            "size": size,
            "manifest_id": manifest_id,
            "artifact_id": entry["id"],
            "manifest_sha256": _sha(entry.get("sha256"), f"{relative} manifest digest"),
        }
    return list(items.values())


def _existing(target: Path, item: dict[str, Any]) -> bool:
    """True when an identical file is already there; FetchError when a different one is."""
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise FetchError(f"{item['path']}: target exists and is not a regular file")
    if not target.exists():
        return False
    if target.stat().st_size == item["size"] and _file_sha256(target) == item["sha256"]:
        return True
    raise FetchError(f"{item['path']}: refusing to overwrite an existing different file")


def fetch(transport, campaign_id: str, out: Path, stage: str | None) -> dict[str, Any]:
    items = plan(transport, campaign_id, stage)
    out = out.resolve()
    manifest_body = (
        json.dumps(
            {
                "campaign_id": campaign_id,
                "stage": stage,
                "files": [
                    {"path": item["path"], "size": item["size"], "sha256": item["sha256"]}
                    for item in sorted(items, key=lambda value: value["path"])
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode()
    manifest_path = out / MANIFEST_NAME
    if manifest_path.exists() and (
        manifest_path.is_symlink() or manifest_path.read_bytes() != manifest_body
    ):
        raise FetchError(f"refusing to overwrite an existing different {MANIFEST_NAME}")
    present = {item["path"] for item in items if _existing(out / item["path"], item)}
    temporaries: list[tuple[Path, Path]] = []
    created: list[Path] = []
    linked: list[Path] = []
    try:
        for item in items:
            if item["path"] in present:
                continue
            target = out / item["path"]
            for parent in reversed(target.parents):
                if parent == out or out in parent.parents:
                    if not parent.exists():
                        parent.mkdir()
                        created.append(parent)
                    elif parent.is_symlink() or not parent.is_dir():
                        raise FetchError(f"{item['path']}: a parent is not a plain directory")
            path = (
                f"/artifact-manifests/{quote(item['manifest_id'], safe='')}"
                f"/artifacts/{quote(item['artifact_id'], safe='')}/content"
            )
            status, header_sha, content = transport.fetch_bytes(path)
            if not 200 <= status < 300 or content is None:
                raise FetchError(f"{item['path']}: content read returned {status}")
            temporary = target.parent / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            temporaries.append((temporary, target))
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            actual = _file_sha256(temporary)
            if not (
                len(content) == item["size"]
                and actual == item["sha256"] == item["manifest_sha256"] == header_sha
            ):
                raise FetchError(f"{item['path']}: digest or size mismatch; nothing written")
        for item in items:  # re-check just before any rename: nothing different appeared
            if item["path"] not in present and _existing(out / item["path"], item):
                present.add(item["path"])
        for temporary, target in temporaries:
            if target.exists():  # identical: checked just above
                temporary.unlink()
                continue
            try:
                os.link(temporary, target)  # never replaces a file that appeared meanwhile
            except FileExistsError:
                raise FetchError(f"{target.name}: a file appeared while fetching") from None
            linked.append(target)
            temporary.unlink()
        temporary = out / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
        temporaries = [(temporary, manifest_path)]
        temporary.write_bytes(manifest_body)
        os.replace(temporary, manifest_path)
        temporaries = []
    except BaseException:
        for temporary, _target in temporaries:
            temporary.unlink(missing_ok=True)
        # ADR 0301: no partial set. Only targets this run linked are removed; a file that was
        # already present (or appeared meanwhile) is never touched.
        for target in reversed(linked):
            target.unlink(missing_ok=True)
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise
    return {
        "campaign_id": campaign_id,
        "out": str(out),
        "files": len(items),
        "already_present": len(present),
        "manifest": str(manifest_path),
    }


def run_fetch_outputs(arguments, transport) -> int:
    out: Path = arguments.out
    try:
        if out.exists() and (out.is_symlink() or not out.is_dir()):
            raise FetchError("--out must be a directory")
        out.mkdir(parents=True, exist_ok=True)
        summary = fetch(transport, arguments.campaign_id, out, arguments.stage)
    except FetchError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 1
    except OSError as error:
        print(json.dumps({"error": f"filesystem: {type(error).__name__}"}), file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0
