"""Keep a downloaded library in object storage and work on a slice of it on a remote worker.

Three steps, each on the machine it belongs to:

* ``publish_library`` (where the library is): the files its manifests list go to the configured
  storage as one *fileset*. Only delivery files, their manifests and ``symbols.csv`` are sent: an
  updater script, a readme or a saved download link in the same directory never is.
* ``plan_slice`` (control side): a staging plan for some symbols or collections. It holds
  short-lived URLs of those files, never the vendor's download link or a storage credential.
* ``cut_slice`` (worker, on the loaded files): the archive ingest, which checks every file
  against the vendor's manifest again, then a dated-rows cut of the result.

The storage is duck-typed (``FilesetStorage``); this package does not import or require the
Cloudflare R2 plugin, which provides one. On a worker, as the command of its staging run::

    python -m tessera_trading_historicaldata.library cut --as-of 2026-12-01T00:00:00Z

reads ``$TESSERA_STAGE_DATA`` and writes the cut to ``$TESSERA_STAGE_OUT/cut``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from tessera_control.connector_kit import ConnectorError, RawCustody, ingest, utc_now
from tessera_control.dated_rows import CutSource, DatedRowLog, write_cut

from .archive import HistoricalDataArchiveConnector
from .hdnet import COLLECTIONS, DAILY_MANIFEST, parse_file_name, parse_manifest

CONNECTOR_ID = HistoricalDataArchiveConnector.connector_id
SYMBOLS_FILE = "symbols.csv"
MANIFESTS = ("manifest.json", DAILY_MANIFEST, *(f"{name}/manifest.json" for name in COLLECTIONS))


class FilesetStorage(Protocol):
    """What a storage needs to hold libraries and stage slices of them."""

    def publish_library(
        self,
        connector_id: str,
        root: Path,
        files: Mapping[str, tuple[str, int]],
        *,
        source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fileset(self, fileset_id: str) -> Any: ...

    def staging_plan(self, **options: Any) -> Any: ...


@dataclass(frozen=True)
class LibraryFiles:
    files: dict[str, tuple[str, int]]  # relative path: sha256 and size
    missing: tuple[str, ...]  # listed by a manifest, not on disk


def library_files(
    root: str | os.PathLike[str],
    *,
    collections: Collection[str] = COLLECTIONS,
    never_publish: Iterable[str] = (),
) -> LibraryFiles:
    """The files to publish, with the digests the vendor's manifests give. Data files are not
    read here: the storage hashes each one as it sends it.

    ``never_publish`` names secrets, such as the download link: a manifest or symbol list that
    contains one is refused."""
    top = Path(root)
    if not top.is_absolute() or not top.is_dir() or top.is_symlink():
        raise ConnectorError("the library must be an existing absolute directory")
    unknown = set(collections) - set(COLLECTIONS)
    if unknown:
        raise ConnectorError("unknown collection: " + ", ".join(sorted(unknown)))
    secrets = [value.encode() for value in never_publish if value]
    files: dict[str, tuple[str, int]] = {}
    missing: set[str] = set()

    def read(name: str) -> bytes | None:
        path = top / name
        if path.is_symlink() or path.parent.is_symlink():
            raise ConnectorError(f"{name}: a symlink in the library; refusing it")
        if not path.is_file():
            return None
        content = path.read_bytes()
        if any(secret in content for secret in secrets):
            raise ConnectorError(f"{name}: it contains a value that must not be published")
        return content

    def add(name: str, sha256: str, size: int) -> None:
        if files.setdefault(name, (sha256, size)) != (sha256, size):
            raise ConnectorError(f"{name}: the manifests list it with different contents")

    for name in MANIFESTS:
        if "/" in name and name.split("/")[0] not in collections:
            continue
        content = read(name)
        if content is None:
            continue
        add(name, hashlib.sha256(content).hexdigest(), len(content))
        manifest = parse_manifest(content, name)
        for entry in manifest.entries.values():
            path = f"{manifest.base}/{entry.name}" if manifest.base else entry.name
            if path != SYMBOLS_FILE and not _is_delivery(path, collections):
                continue
            if not (top / path).is_file():
                missing.add(path)
                continue
            add(path, entry.sha256, entry.bytes)
    if not files:
        raise ConnectorError("the library has no manifest")
    symbols = read(SYMBOLS_FILE)
    if symbols is not None and SYMBOLS_FILE not in files:
        add(SYMBOLS_FILE, hashlib.sha256(symbols).hexdigest(), len(symbols))
    return LibraryFiles(files, tuple(sorted(missing)))


def _is_delivery(path: str, collections: Collection[str]) -> bool:
    if path.split("/")[0] not in collections or path.count("/") != 1:
        return False
    try:
        parse_file_name(path)
    except ConnectorError:
        return False
    return True


def publish_library(
    storage: FilesetStorage,
    root: str | os.PathLike[str],
    *,
    collections: Collection[str] = COLLECTIONS,
    never_publish: Iterable[str] = (),
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Publish the library and return the storage's report (``fileset_id`` names it).

    Files of an earlier version that did not change are not sent again. A file that a manifest
    lists and the disk lacks is an error unless ``allow_missing``; the report counts them.
    Nothing local is deleted."""
    found = library_files(root, collections=collections, never_publish=never_publish)
    if found.missing and not allow_missing:
        raise ConnectorError(
            f"{len(found.missing)} files listed by a manifest are not in the library, for "
            f"example {found.missing[0]}"
        )
    report = storage.publish_library(
        CONNECTOR_ID,
        Path(root),
        found.files,
        source={"vendor": "historicaldata.net", "missing_files": len(found.missing)},
    )
    return {**report, "missing_files": len(found.missing)}


def slice_paths(
    available: Iterable[str],
    *,
    symbols: Collection[str] | None = None,
    collections: Collection[str] | None = None,
) -> list[str]:
    """The data files of ``symbols`` (every lifecycle of each) in ``collections``, with the
    manifests the ingest checks them against and the symbol list.

    Cross-section files hold every symbol, so they are included only when no symbol is named.
    A symbol with no file is an error."""
    paths = set(available)
    chosen, seen = set(), set()
    for path in paths:
        folder = path.split("/")[0]
        if path in MANIFESTS or path == SYMBOLS_FILE:
            continue
        if collections is not None and folder not in collections:
            continue
        symbol = parse_file_name(path).symbol
        if symbols is not None and symbol not in symbols:
            continue
        chosen.add(path)
        seen.add(symbol)
    absent = sorted(set(symbols or ()) - seen)
    if absent:
        raise ConnectorError("no file in the library for: " + ", ".join(absent[:10]))
    if not chosen:
        raise ConnectorError("the slice selects no data file")
    folders = {path.split("/")[0] for path in chosen}
    chosen.update(
        name
        for name in (*MANIFESTS, SYMBOLS_FILE)
        if name in paths and ("/" not in name or name.split("/")[0] in folders)
    )
    return sorted(chosen)


def plan_slice(
    storage: FilesetStorage,
    fileset_id: str,
    *,
    issued_for: str,
    issued_by: str | None = None,
    symbols: Collection[str] | None = None,
    collections: Collection[str] | None = None,
    **options: Any,
) -> Any:
    """A staging plan for a slice of a published library. ``issued_for`` names the worker and its
    provider, or the custody of the copy; it is recorded with ``issued_by``. ``options`` go to the
    storage's ``staging_plan`` (``expires``, ``output_expires``, ``max_outputs``,
    ``max_output_bytes``)."""
    available = storage.fileset(fileset_id).paths
    only = slice_paths(available, symbols=symbols, collections=collections)
    return storage.staging_plan(
        fileset_id=fileset_id, only=only, issued_for=issued_for, issued_by=issued_by, **options
    )


def loaded_paths(data: str | os.PathLike[str]) -> list[str]:
    """What to ingest of a loaded slice: its data files and symbol list. The connector reads the
    manifests by itself."""
    top = Path(data)
    found = [path.relative_to(top).as_posix() for path in top.rglob("*") if path.is_file()]
    return sorted(path for path in found if path not in MANIFESTS)


def cut_slice(
    data: str | os.PathLike[str],
    directory: str | os.PathLike[str],
    *,
    as_of: str,
    paths: Iterable[str] | None = None,
    window: Mapping[str, str] | None = None,
    event_bound: str | None = None,
    event_floor: str | None = None,
    settings: Mapping[str, Any] | None = None,
    clock: Callable[[], str] = utc_now,
) -> dict[str, Any]:
    """Ingest loaded library files and write a dated-rows cut of them; the cut's manifest.

    The log and the raw copies are temporary files beside ``data``, removed before this returns.
    They and the cut can take far more disk than the slice (see the README for a measurement).
    Facts the vendor only states at download (``symbols.csv``, manifest metadata) are dated by
    this ingest, so an earlier ``as_of`` leaves them out: never a look ahead."""
    source = Path(data)
    connector = HistoricalDataArchiveConnector(local_root=source, settings=settings)
    request: dict[str, Any] = {"paths": list(paths) if paths is not None else loaded_paths(source)}
    if window is not None:
        request["window"] = dict(window)
    with tempfile.TemporaryDirectory(prefix=".ingest-", dir=source.parent) as work:
        log = DatedRowLog(Path(work) / "rows.jsonl")
        report = ingest(
            connector, request, log=log, custody=RawCustody(Path(work) / "raw"), clock=clock
        )
        if report.status != "appended":
            raise ConnectorError(f"the slice was not ingested ({report.status}): {report.error}")
        return write_cut(
            log,
            directory,
            as_of=as_of,
            sources=[CutSource(CONNECTOR_ID, connector.licence_label, "source")],
            event_bound=event_bound,
            event_floor=event_floor,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tessera_trading_historicaldata.library")
    cut = parser.add_subparsers(dest="command", required=True).add_parser(
        "cut", help="ingest the loaded slice and write a dated-rows cut of it"
    )
    cut.add_argument("--as-of", required=True)
    cut.add_argument("--start", help="first day, YYYY-MM-DD; needs --end")
    cut.add_argument("--end", help="last day, YYYY-MM-DD")
    arguments = parser.parse_args(argv)
    if (arguments.start is None) != (arguments.end is None):
        parser.error("--start and --end go together")
    try:
        data, out = os.environ["TESSERA_STAGE_DATA"], os.environ["TESSERA_STAGE_OUT"]
    except KeyError:
        parser.error("run this inside a staging run: TESSERA_STAGE_DATA and _OUT are not set")
    window = None if arguments.start is None else {"start": arguments.start, "end": arguments.end}
    try:
        manifest = cut_slice(data, Path(out) / "cut", as_of=arguments.as_of, window=window)
    except (ConnectorError, ValueError) as error:  # a DatedRowError is a ValueError
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps({"rows": manifest["row_count"], "rows_sha256": manifest["rows_sha256"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
