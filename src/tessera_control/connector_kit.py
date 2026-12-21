"""Research connector kit: fetch, normalize, keep custody, append dated rows (ADR 0199).

A connector is a thin adapter from one data source to dated rows. The kit, not the
adapter, owns the point-in-time rules:

1. ``fetch`` downloads raw payloads. Each payload is stamped with its download time from the
   kit's clock (``FetchContext.now``) and must fall inside the ingest window.
2. Every payload is kept unchanged in ``RawCustody`` (content addressed by sha256, with an
   append-only index of reference, size and download time) *before* it is parsed.
3. ``normalize`` turns one payload into ``Observation`` values. A connector whose
   ``known_at_basis`` is ``retrieved`` gets the download time as ``known_at``; a ``source``
   connector must give each observation the source's authoritative publication time.
4. The whole batch is validated, then appended atomically to a ``DatedRowLog``. Any
   normalize or validation error halts the ingest: no row is written (raw custody is kept,
   so the failure can be inspected). A halted day is "no data", never a partial day.
5. With ``full_file=True`` the batch is also diffed against what the log already shows for
   this connector: keys that vanished and the share of past values that changed are
   reported, and a share above ``revision_incident_threshold`` is a data incident.

``licence_label`` is declared vocabulary only (a lowercase slug in the licence-label form).
The kit records it in provenance and in cut manifests. It never adds a snapshot licence
label and never feeds provider gating; labels stay a human action (licence_labels.py).

Connectors are discovered from the ``tessera.research_connectors`` entry-point group. A
broken entry point is listed with its error, not fatal. Nothing is discovered or run unless
a caller asks; no connector ships enabled.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import logging
import os
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar, Literal

from .dated_rows import (
    AppendResult,
    CutSource,
    DatedRowLog,
    Key,
    NewObservation,
    Value,
    format_utc,
    parse_utc,
)

CONNECTOR_ENTRY_POINT_GROUP = "tessera.research_connectors"
INGEST_JOURNAL = "ingests.jsonl"
RAW_INDEX = "raw-index.jsonl"
_CONNECTOR_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_REFERENCE_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,2048}$")
_SECRET_HINT = re.compile(r"(key|token|secret|password|credential)", re.IGNORECASE)
KnownAtBasis = Literal["retrieved", "source"]


class ConnectorError(RuntimeError):
    """A connector could not fetch or normalize; the ingest halts with no rows."""


def utc_now() -> str:
    return format_utc(datetime.now(UTC))


@dataclass(frozen=True)
class RawPayload:
    """Bytes exactly as downloaded, with where and when they came from."""

    reference: str
    content: bytes
    retrieved_at: str
    media_type: str = "application/octet-stream"

    @cached_property
    def sha256(self) -> str:
        # computed once per payload. ``_stamp`` reads it for every observation the
        # payload yields, so a property re-hashed the whole payload per row (quadratic in
        # rows x payload size). ``content`` is immutable bytes on a frozen dataclass, so the
        # cached digest can never go stale.
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True)
class Observation:
    """One value a connector read from a payload. The kit decides its ``known_at``."""

    entity: str
    field: str
    event_time: str
    value: Value = None
    dimension: str = ""
    source_known_at: str | None = None
    retracted: bool = False
    attributes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ConnectorProvenance:
    connector_id: str
    connector_version: str
    licence_label: str
    known_at_basis: KnownAtBasis
    config_digest: str

    def to_json(self) -> dict[str, str]:
        return {
            "config_digest": self.config_digest,
            "connector_id": self.connector_id,
            "connector_version": self.connector_version,
            "known_at_basis": self.known_at_basis,
            "licence_label": self.licence_label,
        }

    def cut_source(self) -> CutSource:
        return CutSource(self.connector_id, self.licence_label, self.known_at_basis)


@dataclass
class FetchContext:
    """What the kit hands ``fetch``: the clock that stamps download times."""

    clock: Callable[[], str]

    def now(self) -> str:
        return self.clock()


@dataclass(frozen=True)
class ConnectorLimits:
    """What one connector may be asked to do through the control API, declared by the adapter.

    The operator config can only narrow these (``research-data.json``). ``cost_cents_per_run``
    is the declared vendor cost of one run; a run is refused when today's declared cost would
    pass the operator's ``daily_cost_cents_max`` (0 by default, so only free connectors run)."""

    max_runs_per_day: int = 4
    max_window_days: int = 366
    cost_cents_per_run: int = 0

    def __post_init__(self) -> None:
        for name in ("max_runs_per_day", "max_window_days", "cost_cents_per_run"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ConnectorError(f"{name} must be a non-negative integer")

    def to_json(self) -> dict[str, int]:
        return {
            "cost_cents_per_run": self.cost_cents_per_run,
            "max_runs_per_day": self.max_runs_per_day,
            "max_window_days": self.max_window_days,
        }


class Connector(ABC):
    """Subclass and set the class attributes; implement ``fetch`` and ``normalize``.

    ``public_config`` must hold no secrets: it is digested into provenance. A connector that
    needs a vendor key names it in ``secret_names``; the operator maps each name to a
    ``credential-ref:`` in private operator config, and ``from_operator`` receives the value.
    Agents never pass, see or get back a secret.

    For the control API (all optional; a connector without ``from_operator`` is listed but
    cannot run there): ``request_model`` validates the public ingest request an agent may
    propose, ``limits`` declares rate and cost limits, and ``from_operator`` builds the
    connector from operator-only ``settings`` and resolved ``secrets``."""

    connector_id: ClassVar[str]
    connector_version: ClassVar[str] = "0"
    licence_label: ClassVar[str] = "unlabelled"
    known_at_basis: ClassVar[KnownAtBasis] = "retrieved"
    request_model: ClassVar[type[Any] | None] = None
    secret_names: ClassVar[tuple[str, ...]] = ()
    limits: ClassVar[ConnectorLimits] = ConnectorLimits()

    @classmethod
    def from_operator(
        cls, settings: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> Connector:  # pragma: no cover - adapters override
        raise ConnectorError(f"{cls.__name__} cannot be run from the control API")

    @classmethod
    def runnable(cls) -> bool:
        return getattr(cls.from_operator, "__func__", None) is not Connector.from_operator.__func__

    def public_config(self) -> Mapping[str, Any]:
        return {}

    @abstractmethod
    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        """Download raw payloads. Stamp each ``retrieved_at`` with ``context.now()``."""

    @abstractmethod
    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        """Parse one payload into observations. Raise on anything unexpected."""

    def provenance(self) -> ConnectorProvenance:
        return provenance_of(self)


def provenance_of(connector: Connector) -> ConnectorProvenance:
    connector_id = getattr(connector, "connector_id", None)
    if not isinstance(connector_id, str) or not _CONNECTOR_ID_RE.match(connector_id):
        raise ConnectorError("connector_id must be a dotted lowercase id")
    if not _LABEL_RE.match(str(connector.licence_label)):
        raise ConnectorError("licence_label must be a lowercase slug (declared vocabulary)")
    if connector.known_at_basis not in ("retrieved", "source"):
        raise ConnectorError("known_at_basis must be retrieved or source")
    config = dict(connector.public_config())
    _refuse_secret_like(config)
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return ConnectorProvenance(
        connector_id=connector_id,
        connector_version=str(connector.connector_version),
        licence_label=connector.licence_label,
        known_at_basis=connector.known_at_basis,
        config_digest=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    )


def secret_like(name: str) -> bool:
    """The kit's own hint plus the modules' widened secret-name list (review 2, M-9)."""
    from .research_module_state import SECRET_NAME_RE

    return bool(_SECRET_HINT.search(name) or SECRET_NAME_RE.search(name))


def _refuse_secret_like(config: Mapping[str, Any]) -> None:
    for name in config:
        if secret_like(str(name)):
            raise ConnectorError(
                f"public_config field {name!r} looks like a secret; keep secrets out of it"
            )


class RawCustody:
    """Content-addressed raw payloads plus an append-only index (zone 1 custody)."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)

    def keep(self, payload: RawPayload, connector_id: str) -> str:
        digest = payload.sha256
        blob = self.root / "raw" / digest[:2] / digest
        blob.parent.mkdir(parents=True, exist_ok=True)
        if blob.exists():
            if hashlib.sha256(blob.read_bytes()).hexdigest() != digest:
                raise ConnectorError(f"raw payload {digest} in custody is corrupt")
        else:
            temporary = blob.with_suffix(".partial")
            temporary.write_bytes(payload.content)
            os.replace(temporary, blob)
        self._journal(
            RAW_INDEX,
            {
                "connector_id": connector_id,
                "media_type": payload.media_type,
                "reference": payload.reference,
                "retrieved_at": payload.retrieved_at,
                "sha256": digest,
                "size": len(payload.content),
            },
        )
        return digest

    def read(self, digest: str) -> bytes:
        content = (self.root / "raw" / digest[:2] / digest).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise ConnectorError(f"raw payload {digest} in custody is corrupt")
        return content

    def index(self) -> list[dict[str, Any]]:
        return self._read_journal(RAW_INDEX)

    def ingests(self) -> list[dict[str, Any]]:
        """Finished ingest reports (appended, unchanged or halted), oldest first."""
        return [e for e in self._read_journal(INGEST_JOURNAL) if e.get("event") != "started"]

    def journal(self) -> list[dict[str, Any]]:
        """Every journal entry, ``started`` ones included."""
        return self._read_journal(INGEST_JOURNAL)

    def _journal(self, name: str, entry: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        with (self.root / name).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _read_journal(self, name: str) -> list[dict[str, Any]]:
        path = self.root / name
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@dataclass
class IngestReport:
    """Outcome of one ingest. ``status`` is appended, unchanged or halted."""

    connector: ConnectorProvenance
    started_at: str
    finished_at: str
    status: Literal["appended", "unchanged", "halted"]
    payloads: list[dict[str, Any]] = field(default_factory=list)
    observations: int = 0
    appended: int = 0
    unchanged: int = 0
    corrections: int = 0
    late_arrivals: int = 0
    revised_in_place: int = 0
    missing: int = 0
    revision_share: float | None = None
    incidents: list[str] = field(default_factory=list)
    error: str | None = None
    log_head: str | None = None
    ingest_id: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "appended": self.appended,
            "connector": self.connector.to_json(),
            "corrections": self.corrections,
            "error": self.error,
            "finished_at": self.finished_at,
            "event": "finished",
            "incidents": list(self.incidents),
            "ingest_id": self.ingest_id,
            "late_arrivals": self.late_arrivals,
            "log_head": self.log_head,
            "missing": self.missing,
            "observations": self.observations,
            "payloads": list(self.payloads),
            "revised_in_place": self.revised_in_place,
            "revision_share": self.revision_share,
            "started_at": self.started_at,
            "status": self.status,
            "unchanged": self.unchanged,
        }


def ingest(
    connector: Connector,
    request: Mapping[str, Any],
    *,
    log: DatedRowLog,
    custody: RawCustody,
    clock: Callable[[], str] = utc_now,
    full_file: bool = False,
    revision_incident_threshold: float | None = None,
    late_arrival: Literal["restamp", "keep_source"] = "restamp",
    redact: Iterable[str] = (),
) -> IngestReport:
    """Fetch, keep, normalize and append one batch atomically. See the module docstring.

    ``full_file=True`` means this request covers everything the connector has recorded in
    ``log`` (a complete vendor file); keys it does not mention are reported as missing.
    ``redact`` lists secret values (vendor keys) that must never reach the report, the
    journal or an error: any occurrence is replaced before anything is written."""
    hidden = tuple(value for value in redact if isinstance(value, str) and len(value) >= 4)
    provenance = provenance_of(connector)
    started = clock()
    start = parse_utc(started, name="clock")
    report = IngestReport(provenance, started, started, "halted", ingest_id=uuid.uuid4().hex)
    observations: list[NewObservation] = []
    try:
        payloads = list(connector.fetch(request, FetchContext(clock)))
        for payload in payloads:
            _check_payload(payload, start, clock)
            if any(value in payload.reference for value in hidden):
                raise ConnectorError("a payload reference must never carry a secret")
            custody.keep(payload, provenance.connector_id)
            report.payloads.append(
                {
                    "reference": payload.reference,
                    "retrieved_at": payload.retrieved_at,
                    "sha256": payload.sha256,
                    "size": len(payload.content),
                }
            )
        for payload in payloads:
            for obs in connector.normalize(payload):
                observations.append(_stamp(obs, payload, provenance))
        report.observations = len(observations)
        # M-8: plan, journal and append under the log's writer lock (reloaded first).
        with log.locked():
            recorded_at = clock()
            result = log.plan(observations, recorded_at=recorded_at, late_arrival=late_arrival)
            if full_file:
                _diff(report, log, observations, result, provenance.connector_id)
                if (
                    revision_incident_threshold is not None
                    and report.revision_share is not None
                    and report.revision_share > revision_incident_threshold
                ):
                    report.incidents.append("revision_share_above_threshold")
            if result.appended:
                # L-7: a ``started`` entry names the head the append will produce *before*
                # the rows are written, so a crash in between is visible in the journal.
                _, head_after = log.encode(result)
                custody._journal(
                    INGEST_JOURNAL,
                    {
                        "connector": provenance.to_json(),
                        "event": "started",
                        "ingest_id": report.ingest_id,
                        "log_head_after": head_after,
                        "log_head_before": result.planned_head,
                        "rows": len(result.appended),
                        "started_at": started,
                    },
                )
            log.write(result)
    except Exception as failure:  # noqa: BLE001 - any adapter failure halts with no rows
        report.status = "halted"
        report.error = _redacted(f"{type(failure).__name__}: {failure}", hidden)
        report.incidents.append("halted_no_rows_written")
        report.finished_at = clock()
        report.log_head = log.head_digest
        custody._journal(INGEST_JOURNAL, report.to_json())
        return report
    _count(report, result)
    report.status = "appended" if result.appended else "unchanged"
    report.finished_at = clock()
    report.log_head = log.head_digest
    custody._journal(INGEST_JOURNAL, report.to_json())
    return report


def _redacted(text: str, hidden: tuple[str, ...]) -> str:
    for value in hidden:
        text = text.replace(value, "[redacted]")
    return text


def _check_payload(payload: RawPayload, start: datetime, clock: Callable[[], str]) -> None:
    if not isinstance(payload, RawPayload) or not isinstance(payload.content, bytes):
        raise ConnectorError("fetch must yield RawPayload values with bytes content")
    if not _REFERENCE_RE.match(payload.reference):
        raise ConnectorError("payload reference must be 1-2048 printable characters")
    retrieved = parse_utc(payload.retrieved_at, name="retrieved_at")
    if retrieved < start or retrieved > parse_utc(clock(), name="clock"):
        raise ConnectorError("retrieved_at must be stamped from the kit clock during the ingest")


def _stamp(obs: Observation, payload: RawPayload, provenance: ConnectorProvenance):
    if not isinstance(obs, Observation):
        raise ConnectorError("normalize must yield Observation values")
    if provenance.known_at_basis == "source":
        if obs.source_known_at is None:
            raise ConnectorError("a source-basis connector must give every source_known_at")
        known_at = obs.source_known_at
        if parse_utc(known_at, name="source_known_at") > parse_utc(payload.retrieved_at):
            raise ConnectorError("source_known_at is after the payload was downloaded")
    else:
        known_at = payload.retrieved_at
    return NewObservation(
        entity=obs.entity,
        field=obs.field,
        event_time=obs.event_time,
        dimension=obs.dimension,
        value=obs.value,
        retracted=obs.retracted,
        attributes=tuple(sorted(obs.attributes)),
        known_at=known_at,
        source=provenance.connector_id,
        payload_sha256=payload.sha256,
    )


def _diff(
    report: IngestReport,
    log: DatedRowLog,
    observations: list[NewObservation],
    result: AppendResult,
    connector_id: str,
) -> None:
    """Compare a full file with the log: vanished keys and the share of changed values."""
    seen = {obs.key for obs in observations}
    before = {
        key
        for key in log.keys(connector_id)
        if (row := log.visible(key)) is not None and not row.retracted
    }
    report.missing = len(before - seen)
    changed: set[Key] = {row.key for row in result.appended if row.key in before}
    report.revision_share = (len(changed) / len(before)) if before else None
    if report.missing:
        report.incidents.append("keys_missing_from_full_file")


def _count(report: IngestReport, result: AppendResult) -> None:
    report.appended = len(result.appended)
    report.unchanged = result.unchanged
    report.corrections = result.corrections
    report.late_arrivals = len(result.late_arrivals)
    report.revised_in_place = len(result.revised_in_place)
    if result.revised_in_place:
        report.incidents.append("source_revised_history_in_place")
    if result.late_arrivals:
        report.incidents.append("late_arrival_before_a_recorded_release")


# -- discovery -----------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveredConnector:
    name: str
    value: str
    connector: type[Connector] | None
    error: str | None = None


def _entry_points(group: str) -> Any:
    return importlib.metadata.entry_points(group=group)


def discover_connectors() -> tuple[DiscoveredConnector, ...]:
    """Installed connector classes. A broken entry point is listed with its error."""
    found = []
    for entry in sorted(_entry_points(CONNECTOR_ENTRY_POINT_GROUP), key=lambda e: e.name):
        try:
            loaded = entry.load()
            if not (isinstance(loaded, type) and issubclass(loaded, Connector)):
                raise TypeError("entry point is not a Connector subclass")
            found.append(DiscoveredConnector(entry.name, entry.value, loaded))
        except Exception as failure:  # noqa: BLE001 - a broken plugin must not break discovery
            found.append(
                DiscoveredConnector(entry.name, entry.value, None, f"{type(failure).__name__}")
            )
    return tuple(found)


def interrupted_ingests(custody: RawCustody, log: DatedRowLog) -> list[dict[str, Any]]:
    """``started`` entries with no finished report (L-7), and whether their rows landed.

    ``rows_written`` is true when the log contains the head the append was to produce: the
    rows are in the log but the report was lost. False means the append never happened."""
    entries = custody.journal()
    finished = {e.get("ingest_id") for e in entries if e.get("event") != "started"}
    heads = log.chain_heads()
    return [
        {
            "ingest_id": entry["ingest_id"],
            "connector_id": entry["connector"]["connector_id"],
            "started_at": entry["started_at"],
            "rows": entry["rows"],
            "rows_written": entry["log_head_after"] in heads,
        }
        for entry in entries
        if entry.get("event") == "started" and entry.get("ingest_id") not in finished
    ]


# -- secrets in HTTP client logs -------------------------------------------------------------

REDACTED = "[redacted]"
# httpx logs each request line (URL included) and httpcore logs connection details. Filters
# on a logger do not apply to records of its children, so every logger is named.
HTTP_CLIENT_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


class RedactSecrets(logging.Filter):
    """Replaces each secret with ``[redacted]`` in a log record's message and arguments.

    Tuple and mapping arguments are cleaned one by one (non-text arguments such as an
    ``httpx.URL`` become text only when they carry a secret); a message that still carries a
    secret once formatted is replaced by its redacted formatted text."""

    def __init__(self, secrets: Iterable[str]):
        super().__init__()
        self.secrets = tuple(
            sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True)
        )

    def _clean(self, value: Any) -> Any:
        if isinstance(value, str):
            text = value
        else:
            try:
                text = str(value)
            except Exception:  # noqa: BLE001 - an unprintable argument cannot leak text
                return value
            if not any(secret in text for secret in self.secrets):
                return value
        for secret in self.secrets:
            text = text.replace(secret, REDACTED)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.secrets:
            return True
        record.msg = self._clean(record.msg)
        if isinstance(record.args, Mapping):
            record.args = {key: self._clean(value) for key, value in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(self._clean(value) for value in record.args)
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - leave a malformed record to logging's own handling
            return True
        if any(secret in message for secret in self.secrets):
            record.msg, record.args = self._clean(message), None
        return True


@contextmanager
def redacted_http_logs(
    secrets: Iterable[str], loggers: Iterable[str] = HTTP_CLIENT_LOGGERS
) -> Iterator[None]:
    """Redact ``secrets`` from the HTTP client loggers' records while the block runs; the
    filter is removed again on exit, however the block ends."""
    redactor = RedactSecrets(secrets)
    attached = [logging.getLogger(name) for name in loggers]
    for logger in attached:
        logger.addFilter(redactor)
    try:
        yield
    finally:
        for logger in attached:
            logger.removeFilter(redactor)
