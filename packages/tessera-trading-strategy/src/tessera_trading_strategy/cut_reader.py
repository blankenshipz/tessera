"""Rows of a point-in-time cut, read from its own files and checked against its manifest.

A cut is a directory with a manifest (``dated-rows.json``) and either one rows file
(``tessera-dated-rows-v1``) or segments by connector and event month (``tessera-dated-rows-v2``).
The stage has no control database, so the files are parsed here.

No row of a file is given out before that whole file matched its sha256. Files are checked one
at a time, so a damaged later segment is refused after the rows of earlier ones were given out:
a caller must not keep results from an iteration that raised.

The manifest is the root of trust. Whether it is the approved one is for the caller to decide,
by comparing ``CutInfo.manifest_sha256``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import LATEST_MODE_FORBIDDEN, SEGMENT_DIGEST_MISMATCH, StrategyError

# Core's names, repeated so that this module needs the standard library only.
CUT_MANIFEST = "dated-rows.json"
CUT_ROWS = "dated-rows.jsonl"
CUT_VERSION_V1 = "tessera-dated-rows-v1"
CUT_VERSION_V2 = "tessera-dated-rows-v2"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_AS_OF = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_SEGMENT_PATH = re.compile(
    r"segments/[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*/[0-9]{4}-[0-9]{2}/part-[0-9]+\.jsonl"
)


@dataclass(frozen=True)
class CutFile:
    """One rows file as the manifest lists it. ``size`` is None for v1, which gives none."""

    path: str
    sha256: str
    rows: int
    size: int | None = None


@dataclass(frozen=True)
class CutInfo:
    """What a cut's manifest says. Its rows files are not read for this."""

    manifest_sha256: str
    version: str
    mode: str
    as_of: str
    row_count: int
    files: tuple[CutFile, ...] = field(repr=False)

    @property
    def cut_id(self) -> str:
        """The manifest's sha256: it pins every row. A cut's files carry no other id."""
        return self.manifest_sha256


def _damaged(detail: str) -> StrategyError:
    return StrategyError(SEGMENT_DIGEST_MISMATCH, detail)


def inspect_cut(directory: str | Path) -> CutInfo:
    """The cut's metadata, for either mode. A missing or malformed manifest is refused."""
    path = Path(directory) / CUT_MANIFEST
    try:
        content = path.read_bytes()
    except OSError as error:
        raise _damaged(f"{path} could not be read: {error}") from error
    try:
        manifest = json.loads(content)
    except (ValueError, RecursionError) as error:
        raise _damaged(f"{path} is not JSON") from error
    if not isinstance(manifest, dict):
        raise _damaged(f"{path} is not an object")
    version, mode, as_of = (manifest.get(name) for name in ("version", "mode", "as_of"))
    if version not in (CUT_VERSION_V1, CUT_VERSION_V2):
        raise _damaged(f"{path} has the unknown version {version!r}")
    # A log export has no as_of, so it is not a point-in-time cut.
    if manifest.get("kind") != "as_of_cut" or mode not in ("latest", "vintages"):
        raise _damaged(f"{path} is not an as_of_cut in latest or vintages mode")
    if not isinstance(as_of, str) or not _AS_OF.fullmatch(as_of):
        raise _damaged(f"{path} has no as_of like 2022-12-01T09:00:00Z")
    files = _v1_files(manifest) if version == CUT_VERSION_V1 else _v2_files(manifest)
    row_count = _count(manifest.get("row_count"), "row_count")
    if row_count != sum(file.rows for file in files):
        raise _damaged("the manifest's row_count is not the sum of its segments' rows")
    return CutInfo(
        manifest_sha256=hashlib.sha256(content).hexdigest(),
        version=version,
        mode=mode,
        as_of=as_of,
        row_count=row_count,
        files=files,
    )


def read_cut_rows(directory: str | Path) -> Iterator[dict[str, Any]]:
    """Every row of a ``vintages`` cut as its parsed JSON object, in the cut's order.

    The manifest, the mode and the presence of every listed file are checked by this call; each
    file's digest is checked when the iteration reaches it. A row's ``superseded_at`` is relative
    to the cut's time and must not be used in an earlier decision.
    """
    root = Path(directory)
    info = inspect_cut(root)
    if info.mode != "vintages":
        raise StrategyError(
            LATEST_MODE_FORBIDDEN,
            "a strategy run needs a vintages cut: a latest cut holds only the values known at "
            f"{info.as_of}, not those known at each decision",
        )
    for file in info.files:
        if not (root / file.path).is_file():
            raise _damaged(f"{file.path} is listed in the manifest but is not a file in the cut")
    return _rows(root, info.files)


def _rows(root: Path, files: tuple[CutFile, ...]) -> Iterator[dict[str, Any]]:
    for file in files:
        try:
            # One handle for both passes, so the bytes parsed are of the file that was checked.
            with (root / file.path).open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if digest != file.sha256 or file.size not in (None, handle.tell()):
                    raise _damaged(f"{file.path} does not match the manifest's sha256 and size")
                handle.seek(0)
                number = 0
                for number, line in enumerate(handle, start=1):
                    yield _row(line, file.path, number)
        except OSError as error:
            raise _damaged(f"{file.path} could not be read: {error}") from error
        if number != file.rows:
            raise _damaged(f"{file.path} has {number} rows, the manifest lists {file.rows}")


def _row(line: bytes, path: str, number: int) -> dict[str, Any]:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError) as error:
        raise _damaged(f"{path} line {number} is not JSON") from error
    if not isinstance(row, dict):
        raise _damaged(f"{path} line {number} is not a row")
    return row


def _count(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise _damaged(f"the manifest's {name} must be a whole number")
    return value


def _digest(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise _damaged(f"the manifest's {name} must be a sha256")
    return value


def _v1_files(manifest: dict[str, Any]) -> tuple[CutFile, ...]:
    if manifest.get("rows_path") != CUT_ROWS:
        raise _damaged(f"the manifest's rows_path must be {CUT_ROWS}")
    digest = _digest(manifest.get("rows_sha256"), "rows_sha256")
    return (CutFile(CUT_ROWS, digest, _count(manifest.get("row_count"), "row_count")),)


def _v2_files(manifest: dict[str, Any]) -> tuple[CutFile, ...]:
    segments = manifest.get("segments")
    if not isinstance(segments, list):
        raise _damaged("the manifest's segments must be a list")
    files = []
    for entry in segments:
        path = entry.get("path") if isinstance(entry, dict) else None
        # The pattern has no "..", so a listed path cannot leave the cut.
        if not isinstance(path, str) or not _SEGMENT_PATH.fullmatch(path):
            raise _damaged("a segment path must be segments/<connector>/<YYYY-MM>/part-<n>.jsonl")
        files.append(
            CutFile(
                path=path,
                sha256=_digest(entry.get("sha256"), f"sha256 of {path}"),
                rows=_count(entry.get("rows"), f"rows of {path}"),
                size=_count(entry.get("size"), f"size of {path}"),
            )
        )
    if len({file.path for file in files}) != len(files):
        raise _damaged("the manifest lists a segment twice")
    listed = [[file.path, file.sha256, file.size, file.rows] for file in files]
    root = hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode("ascii")).hexdigest()
    if manifest.get("segments_root") != root:
        raise _damaged("the manifest's segments_root does not match its segments")
    return tuple(files)
