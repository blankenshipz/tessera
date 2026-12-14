"""Local file connector: dated rows from CSV files on disk (ADR 0199).

For tests, fixtures and hand-curated files. It reads only paths under its ``root`` and makes
no network calls. Columns: ``entity``, ``field``, ``event_time``, ``value``, and optionally
``dimension``, ``known_at`` (required when ``known_at_basis`` is ``source``) and
``retracted`` (``true``/``false``). Values parse as integer, then number, else text; an
empty cell is null. Fixtures must be synthetic: never commit vendor or licensed data.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from .connector_kit import (
    Connector,
    ConnectorError,
    FetchContext,
    KnownAtBasis,
    Observation,
    RawPayload,
)

REQUIRED_COLUMNS = ("entity", "field", "event_time", "value")
OPTIONAL_COLUMNS = ("dimension", "known_at", "retracted")
MAX_FILE_BYTES = 16 * 1024 * 1024


def _no_parent(value: str) -> str:
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("a path is relative, with no empty, '.' or '..' parts")
    return value


RelativePath = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9._/-]{1,512}$"),
    AfterValidator(_no_parent),
]


class LocalFileRequest(BaseModel):
    """The public ingest request: relative paths under the operator's root."""

    model_config = ConfigDict(extra="forbid", strict=True)

    paths: Annotated[list[RelativePath], Field(min_length=1, max_length=64)]


class LocalFileConnector(Connector):
    connector_id = "local.files"
    connector_version = "1"
    request_model = LocalFileRequest

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        """The root (and any label) come from operator config, never from an agent."""
        root = settings.get("root")
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise ConnectorError("local.files needs an absolute operator root")
        return cls(
            root,
            licence_label=str(settings.get("licence_label", "unlabelled")),
            known_at_basis=settings.get("known_at_basis", "retrieved"),
        )

    def __init__(
        self,
        root: str | Path,
        *,
        connector_id: str | None = None,
        licence_label: str = "unlabelled",
        known_at_basis: KnownAtBasis = "retrieved",
    ):
        self.root = Path(root).resolve()
        if connector_id is not None:
            self.connector_id = connector_id
        self.licence_label = licence_label
        self.known_at_basis = known_at_basis

    def public_config(self) -> Mapping[str, Any]:
        # The root path is local detail; only its name goes into the provenance digest.
        return {"root_name": self.root.name}

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        paths = request.get("paths")
        if not isinstance(paths, list | tuple) or not paths:
            raise ConnectorError("request needs a non-empty list of relative paths")
        for relative in paths:
            path = (self.root / str(relative)).resolve()
            if not path.is_relative_to(self.root) or not path.is_file():
                raise ConnectorError(f"{relative!r} is not a file under the connector root")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ConnectorError(f"{relative!r} is larger than {MAX_FILE_BYTES} bytes")
            content = path.read_bytes()
            yield RawPayload(
                reference=f"file:{path.relative_to(self.root).as_posix()}",
                content=content,
                retrieved_at=context.now(),
                media_type="text/csv",
            )

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        text = payload.content.decode("utf-8")
        reader = csv.DictReader(io.StringIO(text))
        columns = tuple(reader.fieldnames or ())
        missing = [c for c in REQUIRED_COLUMNS if c not in columns]
        unknown = [c for c in columns if c not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS]
        if missing or unknown:
            raise ConnectorError(f"columns missing {missing} or unknown {unknown}")
        for record in reader:
            retracted = (record.get("retracted") or "false").strip().lower()
            if retracted not in ("true", "false"):
                raise ConnectorError("retracted must be true or false")
            yield Observation(
                entity=record["entity"],
                field=record["field"],
                event_time=record["event_time"],
                dimension=record.get("dimension") or "",
                value=None if retracted == "true" else parse_cell(record["value"]),
                retracted=retracted == "true",
                source_known_at=record.get("known_at") or None,
            )


def parse_cell(text: str | None) -> int | float | str | None:
    if text is None or text == "":
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return text
    return number if number == number and abs(number) != float("inf") else text
