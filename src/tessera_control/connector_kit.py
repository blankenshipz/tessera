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
   ``validate_ingest`` stops after step 3's checks and the plan, and never writes a row;
   ``replay_ingest`` starts from custody instead of ``fetch``, and never contacts the vendor.
   ``reconcile`` then lets a connector match the batch with what the log already holds.
4. The whole batch is validated, then appended atomically to a ``DatedRowLog``. Any
   normalize or validation error halts the ingest: no row is written (raw custody is kept,
   so the failure can be inspected). A halted day is "no data", never a partial day. The
   next ingest repairs what a killed writer left (``recover_log``).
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

import contextlib
import errno
import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import stat
import tempfile
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TypeVar

# Re-exported: adapters may take the shared spacing and retry helpers from here.
from .connector_http import (  # noqa: F401
    PROCESS_LIMITER,
    RETRY_AFTER_CAP_SECONDS,
    RETRYABLE_STATUS,
    CappedResponse,
    HostRateLimiter,
    ResponseTooLarge,
    RetryPolicy,
    iter_capped,
    limiter_for,
    parse_retry_after,
    read_capped,
    send_capped,
    send_with_retry,
)
from .dated_rows import (
    MAX_ATTRIBUTE_TEXT,
    SOURCE_TIME_ATTRIBUTE,
    AppendResult,
    AppendRollbackFailed,
    CutSource,
    DatedRowError,
    DatedRowLog,
    InvalidRow,
    Key,
    NewObservation,
    ReplayedDownload,
    Value,
    append_or_rollback,
    format_utc,
    parse_utc,
    row_label,
)

_logger = logging.getLogger(__name__)

CONNECTOR_ENTRY_POINT_GROUP = "tessera.research_connectors"
INGEST_JOURNAL = "ingests.jsonl"
RAW_INDEX = "raw-index.jsonl"
ROLLBACK_FAILED = "append_rollback_failed_log_state_unknown"
VALIDATED = "validated"  # the journal event of a ``validate_ingest``; never an ingest
_CONNECTOR_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MAX_REFERENCE_TEXT = 2048
_REFERENCE_RE = re.compile(rf"^[^\x00-\x1f\x7f]{{1,{MAX_REFERENCE_TEXT}}}$")
_SECRET_HINT = re.compile(r"(key|token|secret|password|credential)", re.IGNORECASE)
KnownAtBasis = Literal["retrieved", "source"]


# What an operator may choose for one invalid vendor row: stop the ingest with no rows (the
# default), or leave the row out and write a ``*.rejected`` marker row in its place.
BAD_ROWS = ("halt", "skip_and_flag")
BadRows = Literal["halt", "skip_and_flag"]


class ConnectorError(RuntimeError):
    """A connector could not fetch or normalize; the ingest halts with no rows.

    ``row_code`` marks an error confined to one vendor row: a short reason code. Only such an
    error may be turned into a marker row under ``bad_rows="skip_and_flag"``."""

    def __init__(self, *args: Any, row_code: str | None = None):
        super().__init__(*args)
        self.row_code = row_code


def utc_now() -> str:
    return format_utc(datetime.now(UTC))


def write_durably(path: Path, content: bytes) -> None:
    """Replace ``path`` with ``content`` atomically, and so that it survives a power loss.

    A temporary file of its own name in the same directory is written, fsynced and renamed,
    then the directory is fsynced (and the parents of any directory made here). Concurrent
    writers never share a temporary file; a failure leaves ``path`` as it was."""
    missing = [d for d in (path.parent, *path.parent.parents) if not d.exists()]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name[:80]}.", suffix=".partial", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            # mkstemp makes the file private; let those read it whom its directory lets in.
            # Never group- or world-writable. (Reading the umask would change it briefly for
            # every thread, so it is not consulted.)
            os.fchmod(handle.fileno(), stat.S_IMODE(path.parent.stat().st_mode) & 0o644)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    for directory in (path.parent, *(d.parent for d in missing)):
        fsync_directory(directory)


def fsync_directory(directory: Path) -> None:
    """Fsync a directory; a filesystem that cannot do that for directories is accepted."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as failure:
        if failure.errno not in (errno.EINVAL, errno.EBADF, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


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


def rejected_row(
    error: ConnectorError,
    row: Any,
    *,
    entity: str,
    field: str,
    event_time: str,
    dimension: str,
    known_at: str,
    attributes: Iterable[tuple[str, str]] = (),
) -> Observation:
    """The marker row for one vendor row left out under ``bad_rows="skip_and_flag"``.

    Its value is the error's ``row_code``. ``reason`` is the error text and ``row_sha256`` the
    digest of the vendor row (``row_digest``), which raw custody still holds unchanged."""
    named = dict(attributes)
    named["reason"] = str(error)[:MAX_ATTRIBUTE_TEXT]
    named["row_sha256"] = row_digest(row)
    return Observation(
        entity=entity,
        field=field,
        event_time=event_time,
        value=error.row_code,
        dimension=dimension,
        source_known_at=known_at,
        attributes=tuple(sorted(named.items())),
    )


def row_digest(row: Any) -> str:
    """sha256 of one parsed vendor row as canonical JSON."""
    text = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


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
    """What the kit hands ``fetch``: the clock that stamps download times, and a place to
    report an item the vendor has nothing for (``skip``) without halting the run."""

    clock: Callable[[], str]
    skipped: list[dict[str, str]] = field(default_factory=list)

    def now(self) -> str:
        return self.clock()

    def skip(self, reference: str, reason: str) -> None:
        self.skipped.append({"reason": reason, "reference": reference})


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
    # Every HTTP response the vendor sent, whatever its status, counted by the adapter. None:
    # the adapter does not count, so a failed run cannot show it never reached the vendor.
    vendor_responses: int | None = None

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

    def reconcile(
        self,
        observations: list[NewObservation],
        log: DatedRowLog,
        payloads: Sequence[Mapping[str, Any]],
    ) -> list[NewObservation]:
        """The batch to plan, given what ``log`` already holds (the default changes nothing).

        For a source whose key can move, or that removes values without saying so: ``normalize``
        sees one payload and never the log. Runs under the writer lock, must not write, and must
        answer the same for a dry run and a replay. ``payloads`` are the report's entries
        (``reference``, ``retrieved_at``, ``sha256``, ``size``)."""
        return observations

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
        """Store one payload under its sha256, durably, before its index entry names it.

        A blob whose bytes do not hash to its name (a power loss can leave an empty one) is
        replaced from this payload, which does."""
        digest = payload.sha256
        blob = self.root / "raw" / digest[:2] / digest
        try:
            held = hashlib.sha256(blob.read_bytes()).hexdigest()
        except FileNotFoundError:
            held = None
        if held != digest:
            if held is not None:
                _logger.warning("raw custody: a damaged blob was replaced from a new download")
            write_durably(blob, payload.content)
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
        return _finished(self._read_journal(INGEST_JOURNAL))

    def repairs(self) -> list[dict[str, Any]]:
        """``torn_tail_repaired`` and ``partial_batch_rolled_back`` entries, oldest first."""
        return [e for e in self._read_journal(INGEST_JOURNAL) if e.get("event") in REPAIR_EVENTS]

    def validations(self) -> list[dict[str, Any]]:
        """``validate_ingest`` reports kept with their payloads, oldest first."""
        return [e for e in self._read_journal(INGEST_JOURNAL) if e.get("event") == VALIDATED]

    def journal(self) -> list[dict[str, Any]]:
        """Every journal entry, ``started`` ones included."""
        return self._read_journal(INGEST_JOURNAL)

    def readable_journal(self) -> list[dict[str, Any] | None]:
        """``journal`` for recovery: an entry that cannot be read is None, in its place.

        Before v0.152.2 an append after a torn last line ran on from it, so one line can be a
        fragment and a whole entry. A torn last line is left out, as ``journal`` does."""
        path = self.root / INGEST_JOURNAL
        if not path.exists():
            return []
        *lines, tail = path.read_bytes().split(b"\n")
        entries = [_json_object(line) for line in lines]
        last = _json_object(tail)
        return entries if last is None else [*entries, last]

    def _journal(self, name: str, entry: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        # Under its own lock, so cutting back a failed append can never cut another writer's.
        with (self.root / name).open("ab+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            if not os.fstat(handle.fileno()).st_size:  # new: its directory entry must last too
                fsync_directory(self.root)
            tail = b""
            if handle.seek(0, os.SEEK_END):
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":  # a killed writer's last line
                    handle.seek(0)
                    content = handle.read()
                    tail = content[content.rfind(b"\n") + 1 :]
            if tail and _is_json(tail):
                line = "\n" + line  # complete but unterminated: finish it
            elif tail:
                os.ftruncate(handle.fileno(), len(content) - len(tail))
            append_or_rollback(handle.fileno(), (line + "\n").encode("utf-8"))

    def _read_journal(self, name: str) -> list[dict[str, Any]]:
        entries, torn = self._scan_journal(name)
        if torn is not None:
            _logger.warning("%s: a damaged last line (%d bytes) was skipped", name, len(torn))
        return entries

    def damaged_tails(self) -> list[dict[str, Any]]:
        """The journals with an unfinished last line, which every reader leaves out.

        A crash part way through an append leaves one, and the next append cuts it off. Empty
        when both journals are whole."""
        found = []
        for name in (INGEST_JOURNAL, RAW_INDEX):
            _, torn = self._scan_journal(name)
            if torn is not None:
                digest = hashlib.sha256(torn).hexdigest()
                found.append({"journal": name, "tail_bytes": len(torn), "tail_sha256": digest})
        return found

    def _scan_journal(self, name: str) -> tuple[list[dict[str, Any]], bytes | None]:
        """Every entry, and the last line when it is damaged and unterminated. Any other damage
        raises ``ValueError``: that is not what a crash leaves, so no reader may pass over it."""
        path = self.root / name
        if not path.exists():
            return [], None
        *lines, tail = path.read_bytes().split(b"\n")
        entries = []
        for number, line in enumerate(lines, start=1):
            entry = _json_object(line)
            if entry is None:
                raise ValueError(f"{name} line {number} is not a journal entry")
            entries.append(entry)
        if tail and (entry := _json_object(tail)) is not None:
            entries.append(entry)  # complete, only its newline is missing
            tail = b""
        return entries, tail or None


REPAIR_EVENTS = ("torn_tail_repaired", "partial_batch_rolled_back")
# An incident, not a repair: the damaged lines stay, so every ingest reports them again.
JOURNAL_UNREADABLE = "journal_unreadable_lines"


def _is_json(line: bytes) -> bool:
    try:
        json.loads(line)
    except ValueError:
        return False
    return True


def _json_object(line: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):  # ValueError covers bytes that are not UTF-8
        return None
    return value if isinstance(value, dict) else None


def _finished(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ingest reports: not ``started``, a dry run or a repair."""
    other = ("started", VALIDATED, *REPAIR_EVENTS)
    return [e for e in entries if e.get("event") not in other]


@dataclass
class IngestReport:
    """Outcome of one ingest. ``status`` is appended, unchanged or halted; a dry run
    (``validate_ingest``) is validated or halted, writes no row, and has a ``plan``."""

    connector: ConnectorProvenance
    started_at: str
    finished_at: str
    status: Literal["appended", "unchanged", "halted", "validated"]
    payloads: list[dict[str, Any]] = field(default_factory=list)
    observations: int = 0
    appended: int = 0
    unchanged: int = 0
    corrections: int = 0
    late_arrivals: int = 0
    revised_in_place: int = 0
    same_time_conflicts: int = 0
    reasserted: int = 0
    missing: int = 0
    revision_share: float | None = None
    incidents: list[str] = field(default_factory=list)
    error: str | None = None
    log_head: str | None = None
    ingest_id: str = ""
    # Items the vendor had nothing for: {"reference", "reason"}.
    skipped: list[dict[str, str]] = field(default_factory=list)
    # False: no vendor response arrived. None: the connector cannot tell.
    vendor_response_received: bool | None = None
    event: str = "finished"
    # What was asked for, and whether every payload of it reached custody: what a replay needs.
    request: Any = None
    full_file: bool = False
    download_complete: bool = False
    replayed_from: str | None = None
    plan: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        dry_run = {} if self.plan is None else {"plan": dict(self.plan)}
        replay = {} if self.replayed_from is None else {"replayed_from": self.replayed_from}
        return {
            **dry_run,
            **replay,
            "appended": self.appended,
            "connector": self.connector.to_json(),
            "corrections": self.corrections,
            "download_complete": self.download_complete,
            "error": self.error,
            "finished_at": self.finished_at,
            "full_file": self.full_file,
            "event": self.event,
            "incidents": list(self.incidents),
            "ingest_id": self.ingest_id,
            "late_arrivals": self.late_arrivals,
            "log_head": self.log_head,
            "missing": self.missing,
            "observations": self.observations,
            "payloads": list(self.payloads),
            "reasserted": self.reasserted,
            "request": self.request,
            "revised_in_place": self.revised_in_place,
            "revision_share": self.revision_share,
            "same_time_conflicts": self.same_time_conflicts,
            "skipped": list(self.skipped),
            "started_at": self.started_at,
            "status": self.status,
            "unchanged": self.unchanged,
            "vendor_response_received": self.vendor_response_received,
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
    late_arrival: Literal["restamp", "keep_source"] | None = None,
    redact: Iterable[str] = (),
    stored: StoredDownload | None = None,
) -> IngestReport:
    """Fetch, keep, normalize and append one batch atomically. See the module docstring.

    ``full_file=True`` means this request covers everything the connector has recorded in
    ``log`` (a complete vendor file); keys it does not mention are reported as missing.
    ``late_arrival`` defaults by basis: ``keep_source`` for a ``source`` connector, so an older
    publication never replaces a newer one, and ``restamp`` for a ``retrieved`` one.
    ``redact`` lists secret values (vendor keys) that must never reach the report, the
    journal or an error: any occurrence is replaced before anything is written.
    ``stored`` replays an earlier download from custody instead of fetching (use
    ``replay_ingest``)."""
    hidden = tuple(value for value in redact if isinstance(value, str) and len(value) >= 4)
    provenance = provenance_of(connector)
    started = clock()
    start = parse_utc(started, name="clock")
    report = IngestReport(provenance, started, started, "halted", ingest_id=uuid.uuid4().hex)
    if late_arrival is None:
        late_arrival = _default_late_arrival(provenance)
    report.request, report.full_file = _public_request(request, hidden), full_file
    context = FetchContext(clock)
    responses_before = connector.vendor_responses
    try:
        if stored is None:
            payloads: Iterable[RawPayload] = _download(
                connector, request, report, start, context, custody, hidden
            )
        else:
            report.replayed_from = stored.ingest_id
            payloads = stored.payloads
            report.payloads = [_payload_entry(payload) for payload in stored.payloads]
        report.download_complete = True
        observations = _normalized(connector, payloads, provenance, hidden)
        report.observations = len(observations)
        # M-8: plan, journal and append under the log's writer lock (reloaded first).
        with log.locked():
            for repair in recover_log(log, custody):
                report.incidents.append(repair["event"])
            observations = connector.reconcile(observations, log, report.payloads)
            report.observations = len(observations)
            recorded_at = clock()
            result = log.plan(
                observations,
                recorded_at=recorded_at,
                late_arrival=late_arrival,
                replayed=None if stored is None else stored.times(),
            )
            if stored is not None:
                _refuse_stale_replay(log, result, stored)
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
                        "recorded_at": recorded_at,
                        "rows": len(result.appended),
                        "started_at": started,
                    },
                )
            log.write(result)
    except Exception as failure:  # noqa: BLE001 - any adapter failure halts with no rows
        report.status = "halted"
        report.error = _failure_text(failure, hidden)
        _note_fetch(report, connector, context, responses_before, hidden)
        report.finished_at = clock()
        if isinstance(failure, AppendRollbackFailed):
            report.incidents.append(ROLLBACK_FAILED)
        else:
            # Nothing reached the log, or ``write`` confirmed its size is back where it was.
            report.incidents.append("halted_no_rows_written")
            report.log_head = log.head_digest
        try:
            custody._journal(INGEST_JOURNAL, report.to_json())
        except (OSError, AppendRollbackFailed):  # a full disk fails both; still report
            report.incidents.append("journal_write_failed")
        return report
    _note_fetch(report, connector, context, responses_before, hidden)
    _count(report, result)
    report.status = "appended" if result.appended else "unchanged"
    report.finished_at = clock()
    report.log_head = log.head_digest
    custody._journal(INGEST_JOURNAL, report.to_json())
    return report


def _default_late_arrival(
    provenance: ConnectorProvenance,
) -> Literal["restamp", "keep_source"]:
    return "keep_source" if provenance.known_at_basis == "source" else "restamp"


def _note_fetch(
    report: IngestReport,
    connector: Connector,
    context: FetchContext,
    responses_before: int | None,
    hidden: tuple[str, ...],
) -> None:
    """What the fetch showed, whether or not it finished."""
    report.skipped = [
        {name: _redacted(text, hidden) for name, text in item.items()} for item in context.skipped
    ]
    if report.replayed_from is not None:
        report.vendor_response_received = False  # custody answered; the vendor was not asked
    elif report.payloads:
        report.vendor_response_received = True
    elif connector.vendor_responses is not None:
        report.vendor_response_received = connector.vendor_responses > (responses_before or 0)


def recover_log(log: DatedRowLog, custody: RawCustody) -> list[dict[str, Any]]:
    """Undo what a killed writer left in ``log``, journal it and return what was found.

    ``DatedRowLog.locked`` already finished or dropped an incomplete last line. What is left
    can still be a partial batch cut at a line boundary, which only the journal can show: the
    newest ``started`` entry has no report, its ``log_head_after`` is not in the log, and
    every row after its ``log_head_before`` carries its connector and ``recorded_at``. Those
    rows are dropped. A complete batch is kept, and so are rows any other writer appended.

    Unreadable journal lines never stop recovery. They are returned as one
    ``journal_unreadable_lines`` entry, which is not journaled because nothing was repaired.
    One of them may hide a newer ``started`` entry whose rows are complete, so no batch is
    rolled back when an unreadable line follows the newest readable ``started`` entry: part
    of a batch may then stay, but valid rows are never removed. A torn last line does not
    count: a ``started`` entry is on disk in full before any of its rows is written."""
    done: list[dict[str, Any]] = []
    with log.locked():
        while log.tail_repairs:
            repair = log.tail_repairs[0]
            entry = {"event": "torn_tail_repaired", "repaired_at": utc_now(), **repair}
            custody._journal(INGEST_JOURNAL, entry)
            log.tail_repairs.pop(0)
            done.append(entry)
        entries = custody.readable_journal()
        if unreadable := entries.count(None):
            _logger.warning("ingest journal: %d unreadable lines skipped", unreadable)
            done.append({"event": JOURNAL_UNREADABLE, "lines": unreadable})
        started = _unfinished_batch(log, entries)
        if started is not None:
            head = started["log_head_before"]
            dropped = log.roll_back_to(head)
            entry = {
                "event": "partial_batch_rolled_back",
                "ingest_id": started["ingest_id"],
                "log_head": head,
                "repaired_at": utc_now(),
                "rows_expected": started["rows"],
                "rows_removed": dropped,
            }
            custody._journal(INGEST_JOURNAL, entry)
            done.append(entry)
    return done


def _unfinished_batch(
    log: DatedRowLog, entries: list[dict[str, Any] | None]
) -> dict[str, Any] | None:
    """The newest ``started`` entry when the log ends part way through its batch.

    None whenever that is not certain: an unreadable line (None) comes after the entry, or
    the entry lacks a field or has one of the wrong type."""
    started = None
    for entry in reversed(entries):
        if entry is None:
            return None
        if entry.get("event") == "started":
            started = entry
            break
    if started is None or not _is_batch(started):
        return None
    for entry in _finished(e for e in entries if e is not None):
        if entry.get("ingest_id") != started["ingest_id"]:
            continue
        # A report that says its rollback failed does not settle what the log holds.
        incidents = entry.get("incidents")
        if not isinstance(incidents, list) or ROLLBACK_FAILED not in incidents:
            return None
    rows = log.rows_after(started["log_head_before"])
    if not rows or len(rows) >= started["rows"] or started["log_head_after"] in log.chain_heads():
        return None
    # Entries journaled before v0.152.2 have no recorded_at: one batch still has only one.
    recorded_at = started.get("recorded_at", rows[0].recorded_at)
    connector_id = started["connector"]["connector_id"]
    if rows[0].recorded < parse_utc(started["started_at"]) or any(
        row.recorded_at != recorded_at or row.source != connector_id for row in rows
    ):
        return None
    return started


def _is_batch(started: dict[str, Any]) -> bool:
    """Whether a ``started`` entry has every field a rollback relies on."""
    connector = started.get("connector")
    texts = [started.get(k) for k in ("ingest_id", "log_head_before", "log_head_after")]
    texts.append(connector.get("connector_id") if isinstance(connector, dict) else None)
    if type(started.get("rows")) is not int or not all(isinstance(t, str) for t in texts):
        return False
    try:
        parse_utc(started.get("started_at"), name="started_at")
    except DatedRowError:
        return False
    return True


def _download(
    connector: Connector,
    request: Mapping[str, Any],
    report: IngestReport,
    start: datetime,
    context: FetchContext,
    custody: RawCustody | None,
    hidden: tuple[str, ...],
) -> Iterable[RawPayload]:
    """Fetch and check every payload, and keep it when there is a custody.

    One at a time: what was downloaded before a later failure is already in custody, and only
    one payload's bytes are in memory. The result reads them back from custody, hash-checked,
    as it is iterated (once). Without a custody the payloads themselves are all there is."""
    payloads: list[RawPayload] = []
    for payload in connector.fetch(request, context):
        _check_payload(payload, start, context.clock)
        if any(value in payload.reference for value in hidden):
            raise ConnectorError("a payload reference must never carry a secret")
        entry = _payload_entry(payload)
        if custody is not None:
            custody.keep(payload, report.connector.connector_id)
            payload = replace(payload, content=b"")
        payloads.append(payload)
        report.payloads.append(entry)
    if custody is None:
        return payloads
    return (
        replace(payload, content=custody.read(entry["sha256"]))
        for payload, entry in zip(payloads, report.payloads, strict=True)
    )


def _payload_entry(payload: RawPayload) -> dict[str, Any]:
    return {
        "reference": payload.reference,
        "retrieved_at": payload.retrieved_at,
        "sha256": payload.sha256,
        "size": len(payload.content),
    }


def _normalized(
    connector: Connector,
    payloads: Iterable[RawPayload],
    provenance: ConnectorProvenance,
    hidden: tuple[str, ...],
) -> list[NewObservation]:
    """Every payload's observations, stamped. A refused one is named by its place."""
    observations: list[NewObservation] = []
    for payload in payloads:
        for obs in connector.normalize(payload):
            try:
                observations.append(_stamp(obs, payload, provenance))
            except (ConnectorError, DatedRowError) as failure:
                if not isinstance(obs, Observation):
                    raise
                label = row_label(
                    obs, len(observations) + 1, clean=lambda text: _redacted(text, hidden)
                )
                raise ConnectorError(f"{label}: {failure}") from None
    return observations


def _failure_text(failure: Exception, hidden: tuple[str, ...]) -> str:
    """The error for a report. Secrets go before an ``InvalidRow`` shortens its texts."""
    text = str(failure)
    if isinstance(failure, InvalidRow):
        text = failure.describe(lambda part: _redacted(part, hidden))
    return _redacted(f"{type(failure).__name__}: {text}", hidden)


def _public_request(value: Any, hidden: tuple[str, ...] = ()) -> Any:
    """The request as plain JSON for the journal, with any secret replaced."""
    if isinstance(value, Mapping):
        return {
            _redacted(str(name), hidden): _public_request(item, hidden)
            for name, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_public_request(item, hidden) for item in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    return _redacted(str(value), hidden)


# -- dry run and replay --------------------------------------------------------------------


def validate_ingest(
    connector: Connector,
    request: Mapping[str, Any],
    *,
    log: DatedRowLog | None = None,
    custody: RawCustody | None = None,
    clock: Callable[[], str] = utc_now,
    full_file: bool = False,
    late_arrival: Literal["restamp", "keep_source"] | None = None,
    redact: Iterable[str] = (),
    ingest_id: str | None = None,
) -> IngestReport:
    """Fetch, normalize, check every row and plan the append, but write no row.

    ``log`` is only read, to plan against what it holds (None: against an empty log); neither
    it nor its lock file is touched. With ``custody`` the payloads are kept and a
    ``validated`` entry is journaled, so ``replay_ingest`` can write the rows later without a
    second download; without it nothing is kept. ``appended`` is always 0 here: the rows an
    ingest would write are ``plan["would_append"]``. ``late_arrival`` defaults as in ``ingest``."""
    hidden = tuple(value for value in redact if isinstance(value, str) and len(value) >= 4)
    provenance = provenance_of(connector)
    started = clock()
    start = parse_utc(started, name="clock")
    report = IngestReport(provenance, started, started, "halted", event=VALIDATED)
    report.ingest_id = ingest_id or uuid.uuid4().hex
    report.request, report.full_file = _public_request(request, hidden), full_file
    if late_arrival is None:
        late_arrival = _default_late_arrival(provenance)
    context = FetchContext(clock)
    responses_before = connector.vendor_responses
    try:
        payloads = _download(connector, request, report, start, context, custody, hidden)
        report.download_complete = True
        observations = _normalized(connector, payloads, provenance, hidden)
        report.observations = len(observations)
        with tempfile.TemporaryDirectory(prefix="tessera-validate-") as empty:
            target = log if log is not None else DatedRowLog(Path(empty) / "rows.jsonl")
            observations = connector.reconcile(observations, target, report.payloads)
            report.observations = len(observations)
            result = target.plan(observations, recorded_at=clock(), late_arrival=late_arrival)
            if full_file:
                _diff(report, target, observations, result, provenance.connector_id)
        _count(report, result)
        report.appended = 0
        days = [row.event_time for row in result.appended]
        report.plan = {
            "entities": len({row.entity for row in result.appended}),
            "event_time_first": min(days, default=None),
            "event_time_last": max(days, default=None),
            "fields": len({row.field for row in result.appended}),
            "would_append": len(result.appended),
        }
        report.status = "validated"
    except Exception as failure:  # noqa: BLE001 - a dry run reports any adapter failure
        report.error = _failure_text(failure, hidden)
        report.incidents.append("halted_no_rows_written")
    _note_fetch(report, connector, context, responses_before, hidden)
    report.finished_at = clock()
    report.log_head = None if log is None else log.head_digest
    if custody is not None:
        custody._journal(INGEST_JOURNAL, report.to_json())
    return report


@dataclass(frozen=True)
class StoredDownload:
    """One complete earlier download, read back from custody and re-hashed."""

    ingest_id: str
    full_file: bool
    payloads: tuple[RawPayload, ...]
    finished_at: str  # of that download's own ingest or validation

    def times(self) -> ReplayedDownload | None:
        """What ``DatedRowLog.plan`` needs to place its late arrivals (None: no payloads)."""
        if not self.payloads:
            return None
        return ReplayedDownload(
            retrieved_at=max((p.retrieved_at for p in self.payloads), key=parse_utc),
            finished_at=self.finished_at,
            payloads=frozenset(p.sha256 for p in self.payloads),
        )


def find_download(
    custody: RawCustody,
    connector_id: str,
    *,
    request: Mapping[str, Any] | None = None,
    ingest_id: str | None = None,
) -> dict[str, Any]:
    """The journal entry of the newest complete download, narrowed by ``ingest_id`` or by the
    exact ``request`` (its window included).

    Complete means every payload reached custody, so a replay never writes part of a day. An
    entry journaled before replay existed does not say so and is not used."""
    wanted = None if request is None else _public_request(request)
    for entry in reversed(custody.journal()):
        if entry.get("event") == "started" or (
            entry.get("connector", {}).get("connector_id") != connector_id
        ):
            continue
        if ingest_id is not None and entry.get("ingest_id") != ingest_id:
            continue
        if wanted is not None and entry.get("request") != wanted:
            continue
        if entry.get("download_complete") is True:
            return entry
    which = "" if ingest_id is None else f" for ingest {ingest_id}"
    raise ConnectorError(
        f"custody holds no complete download of {connector_id}{which} that matches; "
        "run or validate the ingest again"
    )


def _load_download(custody: RawCustody, entry: Mapping[str, Any]) -> StoredDownload:
    media = {(e["sha256"], e["reference"]): e.get("media_type") for e in custody.index()}
    payloads = []
    for item in entry["payloads"]:
        try:
            content = custody.read(item["sha256"])
        except FileNotFoundError:
            raise ConnectorError(f"raw payload {item['sha256']} is not in custody") from None
        payloads.append(
            RawPayload(
                reference=item["reference"],
                content=content,
                retrieved_at=item["retrieved_at"],
                media_type=media.get((item["sha256"], item["reference"]))
                or "application/octet-stream",
            )
        )
    # A replay of a replay still names the download it came from.
    source = entry.get("replayed_from") or entry["ingest_id"]
    finished = next(
        (
            e["finished_at"]
            for e in custody.journal()
            if e.get("ingest_id") == source and e.get("event") not in ("started", *REPAIR_EVENTS)
        ),
        entry["started_at"],
    )
    return StoredDownload(source, bool(entry.get("full_file")), tuple(payloads), finished)


def _refuse_stale_replay(log: DatedRowLog, result: AppendResult, stored: StoredDownload) -> None:
    """Halt when a replay would put its older value over what a later download recorded.

    A row filed under its own time hides nothing. A value revised in place is re-stamped to now
    and so becomes the visible one; so does any row ``keep_source`` stores later than its source
    time (it carries ``source_known_at``). A late arrival re-stamped to the download hides what
    a later download filed under an earlier time."""
    download = stored.times()
    if download is None:
        return
    captured = parse_utc(download.retrieved_at)
    late = set(result.late_arrivals)
    hides = dict.fromkeys(result.revised_in_place)  # None: every release
    hides |= dict.fromkeys(
        row.key for row in result.appended if SOURCE_TIME_ATTRIBUTE in dict(row.attributes)
    )
    for row in result.appended:
        if row.key in late and row.known >= captured:
            hides.setdefault(row.key, row.known)
    for key, through in hides.items():
        if any(
            r.recorded > captured
            and r.payload_sha256 not in download.payloads
            and (through is None or r.known <= through)
            for r in log.releases(key)
        ):
            raise ConnectorError(
                f"a later download already recorded entity={key[0]!r}, field={key[1]!r}, "
                f"event_time={key[2]!r}; replaying ingest {stored.ingest_id} would put an older "
                "value over it (run a new ingest instead)"
            )


def replay_ingest(
    connector: Connector,
    request: Mapping[str, Any] | None = None,
    *,
    log: DatedRowLog,
    custody: RawCustody,
    ingest_id: str | None = None,
    clock: Callable[[], str] = utc_now,
    full_file: bool | None = None,
    late_arrival: Literal["restamp", "keep_source"] | None = None,
    redact: Iterable[str] = (),
) -> IngestReport:
    """Write the rows of an earlier download again, from custody, with no vendor request.

    ``find_download`` picks the download: an ingest or a validation, halted or not. The
    current ``normalize`` reads it, so this is how a connector fix reaches rows that halted.
    ``fetch`` is never called. Every payload keeps its original ``retrieved_at``; only
    ``recorded_at`` is now. ``known_at`` is what the ingest of that download would have given,
    so ``late_arrival`` defaults by basis as in ``ingest``. With ``keep_source`` a late arrival
    is filed at its source time. With ``restamp`` one that is older than a release recorded
    before the download is re-stamped to the download time, so as-of reads before the download
    do not change; releases recorded after the download do not make a row late, so an old replay
    fills in history. As in any ingest, a value that differs from one already recorded for the
    same time (or by this same download) is a revision in place, known only now. A replay halts
    rather than put its value over a later download's. ``full_file`` defaults to the
    download's own. Raises ``ConnectorError`` when there is no such download;
    after that it reports as ``ingest`` does."""
    entry = find_download(
        custody, provenance_of(connector).connector_id, request=request, ingest_id=ingest_id
    )
    stored = _load_download(custody, entry)
    return ingest(
        connector,
        entry["request"],
        log=log,
        custody=custody,
        clock=clock,
        full_file=stored.full_file if full_file is None else full_file,
        late_arrival=late_arrival,
        redact=redact,
        stored=stored,
    )


def _redacted(text: str, hidden: tuple[str, ...]) -> str:
    for value in hidden:
        text = text.replace(value, "[redacted]")
    return text


def _check_payload(payload: RawPayload, start: datetime, clock: Callable[[], str]) -> None:
    if not isinstance(payload, RawPayload) or not isinstance(payload.content, bytes):
        raise ConnectorError("fetch must yield RawPayload values with bytes content")
    if not _REFERENCE_RE.match(payload.reference):
        raise ConnectorError(
            f"payload reference must be 1-{MAX_REFERENCE_TEXT} printable characters"
        )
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
    report.same_time_conflicts = len(result.same_time_conflicts)
    report.reasserted = len(result.reasserted)
    if result.revised_in_place:
        report.incidents.append("source_revised_history_in_place")
    if result.late_arrivals:
        report.incidents.append("late_arrival_before_a_recorded_release")
    if result.same_time_conflicts:
        report.incidents.append("source_values_conflict_at_one_time")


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
    finished = {e.get("ingest_id") for e in _finished(entries)}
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


# -- retrying a vendor request --------------------------------------------------------------

RETRY_ATTEMPTS = 3
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_BACKOFF_SECONDS = 1.0
MAX_RETRY_AFTER_SECONDS = 60.0
_RETRY_AFTER_RE = re.compile(r"^[0-9]{1,6}(\.[0-9]{1,3})?$")


class HttpResponse(Protocol):
    status_code: int

    @property
    def headers(self) -> Mapping[str, str]: ...


ResponseT = TypeVar("ResponseT", bound=HttpResponse)

# The same bounds for an adapter on ``send_with_retry``, which adds per-host spacing shared
# across connectors, HTTP 408 and the date form of ``Retry-After``.
VENDOR_RETRY = RetryPolicy(
    max_retries=RETRY_ATTEMPTS - 1,
    base_delay_seconds=RETRY_BACKOFF_SECONDS,
    max_delay_seconds=MAX_RETRY_AFTER_SECONDS,
    jitter=0.0,
    stop_beyond_cap=True,
)


def request_with_retry(
    send: Callable[[], ResponseT],
    *,
    transport_errors: type[Exception] | tuple[type[Exception], ...],
    on_response: Callable[[], None],
    sleep: Callable[[float], None],
) -> ResponseT:
    """Call ``send`` up to three times while it raises a transport error or answers 429, 500,
    502, 503 or 504, and return the last response or raise the last error unchanged, so the
    adapter keeps its own (redacted) messages.

    Waits 1 s then 2 s, or a numeric ``Retry-After``. One above 60 s is not waited for and not
    ignored: that response is returned at once. ``send`` does its own request spacing, and
    ``on_response`` runs once per response of any status."""
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        wait = RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
        try:
            response = send()
        except transport_errors:
            if attempt == RETRY_ATTEMPTS:
                raise
            sleep(wait)
            continue
        on_response()
        if response.status_code not in RETRY_STATUS or attempt == RETRY_ATTEMPTS:
            return response
        asked = (response.headers.get("Retry-After") or "").strip()
        if _RETRY_AFTER_RE.match(asked):
            wait = float(asked)
            if wait > MAX_RETRY_AFTER_SECONDS:
                return response
        sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover - the last attempt returns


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
