"""The operator's setting of which data classes each agent destination may receive from external
MCP tools (``tessera serve --mcp-destination-data-classes``).

The file is one JSON object, ``{"<destination>": ["public", ...]}``, and a destination is written
exactly as it was enrolled. A destination that is not named receives nothing. The file must be a
regular file of the service user that nobody else can write, like the provider trust file.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

DATA_CLASSES = ("public", "private_derived", "private")
MAX_FILE_BYTES = 64 * 1024
MAX_DESTINATIONS = 64
MAX_DESTINATION_CHARS = 256


class DestinationClassesRefused(ValueError):
    """The file cannot be used, so serve does not start. The text starts with ``code`` and never
    holds anything read from the file."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: --mcp-destination-data-classes {detail}")
        self.code = code


def _malformed(detail: str) -> DestinationClassesRefused:
    return DestinationClassesRefused("mcp_destination_classes_malformed", detail)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _malformed("names a destination twice")
    return found


def parse(raw: bytes) -> dict[str, frozenset[str]]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except DestinationClassesRefused:
        raise
    except (ValueError, RecursionError):
        raise _malformed("is not valid JSON") from None
    if not isinstance(value, dict) or len(value) > MAX_DESTINATIONS:
        raise _malformed(f"must be an object of at most {MAX_DESTINATIONS} destinations")
    for destination, classes in value.items():
        if (
            not 0 < len(destination) <= MAX_DESTINATION_CHARS
            or not destination.isprintable()
            or destination != destination.strip()
        ):
            raise _malformed("has an invalid destination name")
        if (
            not isinstance(classes, list)
            or not all(isinstance(c, str) and c in DATA_CLASSES for c in classes)
            or len(set(classes)) != len(classes)
        ):
            raise _malformed(f"must list unique data classes of {', '.join(DATA_CLASSES)}")
    return {destination: frozenset(classes) for destination, classes in value.items()}


def load_file(path: Path) -> dict[str, frozenset[str]]:
    def unsafe(detail: str) -> DestinationClassesRefused:
        return DestinationClassesRefused("mcp_destination_classes_unsafe_file", detail)

    try:
        # One descriptor for the checks and the read. A FIFO must not block the start.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise unsafe("cannot be read or is a symlink") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise unsafe("must be a regular file")
        if info.st_uid != os.geteuid():
            raise unsafe("must be owned by the service user")
        if info.st_mode & 0o022:
            raise unsafe("must not be group- or world-writable")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_FILE_BYTES:
        raise _malformed("is too large")
    return parse(raw)
