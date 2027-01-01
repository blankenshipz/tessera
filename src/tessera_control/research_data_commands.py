"""Governed data actions: connectors, ingests, the journal, log checks, cuts (ADR 0199).

Agents and people *propose*; the instance owner *runs*.

* Read (``data:read`` for agents, any human of the instance): list connectors with their
  version, licence label, ``known_at`` basis, request schema and limits; read requests, the
  ingest journal, a log's chain check, a cut's files and the availability admission would
  derive.
* Propose (``data:propose``): an ingest (connector, public request, window) or a cut
  (connector, ``as_of`` or a full export). Proposing touches no network and no file.
* Run (owner only, as for experiment locks: a ``human_session`` of the instance owner, or the
  root owner credential labelled ``desktop-owner`` or ``tessera-cli:*``): run a proposed
  ingest or execute a proposed cut. There is no agent tool for this; a delegated rule may
  come later.
* Validate (owner only): fetch and check an ingest and write no row. The download stays in
  custody and the journal, no request row is made and no run slot is spent; a declared cost
  still counts towards the day's cap.
* Replay (owner only): write the rows of an earlier download from custody, with no vendor
  request, slot or cost (after a connector fix, or after a validation).
* Clear stale runs (owner only): close requests a dead process left ``running``. Running an
  ingest or a cut first closes the old ones itself (``sweep_interrupted_running``).
* Adopt (owner only): store executed segmented cuts as one snapshot of a project, with the
  licence labels its connectors declared (``research_cut_adoption``).
* Resync (owner only): copy a connector's local log and custody to the replicating storage
  again, after an ingest whose ``storage_sync`` failed. It never calls the vendor.

A run is checked against the connector's declared limits, narrowed by the operator config
(``research-data.json``): runs per day (failed runs and replays do not count), window length,
and declared cost against ``daily_cost_cents_max``. A connector must be listed in the operator
config to run at all, and runs one ingest at a time (``ingest_already_running``).
Vendor keys are named by secret ref there and resolved only at run time; they are never
stored, logged, journaled or returned (the kit redacts them from errors).

No SQLite write transaction is held while a connector downloads or a cut is written: a run
is marked ``running`` in one short transaction, executed, then recorded in another. Rows,
logs and cuts live in garage-local files behind ``DatedDataStorage`` (``dated_data_store``).

Sealed windows by date (ADR 0345, ``sealed_windows``): proposing, executing and exporting a
cut, and the fold-cut builder, refuse a cut whose event range can meet a window a locked plan
seals for its connector (``sealed_window_refused``), and refuse every cut and export when the
windows cannot be read (``plan_seal_unreadable``). The seal binds every principal, the owner
included. ``sealed_windows_read`` lists the windows.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import sealed_windows
from .approval_trust import AUTOMATION_KEY, decision_class, require_decision_actor
from .connector_fixture import LocalFileConnector
from .connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    discover_connectors,
    find_download,
    ingest,
    interrupted_ingests,
    provenance_of,
    recover_log,
    replay_ingest,
    validate_ingest,
)
from .dated_data_store import DatedDataStorage, LocalDatedDataStorage
from .dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CUT_VERSION_V2,
    SOURCE_TIME_ATTRIBUTE,
    AppendResult,
    DatedRow,
    DatedRowError,
    DatedRowLog,
    LogTampered,
    NewObservation,
    _first_invalid,
    check_event_bound,
    check_event_floor,
    cut_available_at,
    cut_event_coverage,
    cut_event_floor,
    field_last_event_dates,
    write_cut,
    write_log_export,
)
from .external_agents import ExternalAgentStore
from .licensed_admission import LicencePolicyCommands
from .research_data_config import (
    CONFIG_FILE,
    DataConfigError,
    load_data_config,
    resolve_secrets,
)
from .research_module_commands import (
    _audit,
    _owner_rooted,
    owner_decision_label,
    owner_reader,
)
from .research_read_cursor import DATA_DOMAIN, domain_revision, files_revision
from .segment_store import SegmentStore, SegmentStoreError
from .storage_providers import (
    StorageReplication,
    StorageUnavailable,
    describe_storage,
    resolve_storage,
    storage_root,
)
from .store import LOCAL_ORG_ID, Conflict, Forbidden, NotFound, StoreError, _connect, utc_now
from .store import canonical_digest as _digest

READ_SCOPE = "data:read"
PROPOSE_SCOPE = "data:propose"
# The fold-cut builder discloses fold boundaries and the sealed window (lock and plan
# content), so an agent also needs this experiments scope (ADR 0342).
FOLD_CUT_PLAN_SCOPE = "experiments:read"
FOLD_CUT_PLAN_UNRESOLVABLE = "plan_unresolvable"
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_EXPERIMENT_ID = re.compile(r"rexp_[0-9a-f]+")
MAX_EXPORT_BYTES = 16 * 1024 * 1024
DEFAULT_STALE_SECONDS = 3600
MIN_STALE_SECONDS = 60
BUILTIN_CONNECTORS: dict[str, type[Connector]] = {"local.files": LocalFileConnector}

RESEARCH_DATA_REQUESTS_TABLE_SQL = """CREATE TABLE research_data_requests (
    id TEXT PRIMARY KEY CHECK (id GLOB 'dreq_*'),
    kind TEXT NOT NULL CHECK (kind IN ('ingest','cut')),
    connector_id TEXT NOT NULL,
    request_json TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK (length(request_digest)=64),
    status TEXT NOT NULL CHECK (status IN ('proposed','running','succeeded','failed','rejected')),
    approval_class TEXT,
    org_id TEXT NOT NULL REFERENCES organizations(id),
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_credential_id TEXT,
    decided_at TEXT,
    decided_by TEXT REFERENCES principals(id),
    rationale TEXT CHECK (rationale IS NULL OR length(rationale) <= 500),
    cost_cents INTEGER NOT NULL DEFAULT 0 CHECK (cost_cents >= 0),
    started_at TEXT,
    finished_at TEXT,
    result_json TEXT
)"""


def create_research_data_schema(connection: sqlite3.Connection) -> None:
    """Idempotent. Shares the research-module schema 99 migration (no schema number of its own)."""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='research_data_requests'"
    ).fetchone()
    if exists is None:
        connection.execute(RESEARCH_DATA_REQUESTS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_data_requests_by_connector "
            "ON research_data_requests(connector_id, kind, started_at)"
        )


def available_connectors() -> list[tuple[str, type[Connector] | None, str | None]]:
    """(id, class or None, error) for built-in and installed connectors."""
    found: dict[str, tuple[type[Connector] | None, str | None]] = {
        cid: (cls, None) for cid, cls in BUILTIN_CONNECTORS.items()
    }
    for item in discover_connectors():
        if item.connector is None:
            found.setdefault(item.name, (None, item.error))
            continue
        found.setdefault(getattr(item.connector, "connector_id", item.name), (item.connector, None))
    from .trading_plugins import trading_connectors

    for cid, cls, error in trading_connectors():  # only while the trading module is enabled
        found.setdefault(cid, (cls, error))
    return [(cid, cls, error) for cid, (cls, error) in sorted(found.items())]


def _row(row: Any) -> dict[str, Any]:
    value = dict(row)
    value["request"] = json.loads(value.pop("request_json"))
    raw = value.pop("result_json")
    value["result"] = None if raw is None else json.loads(raw)
    return value


# Requests this process is executing now, so clearing stale runs never closes a live one.
_ACTIVE_RUNS: Counter[str] = Counter()
_ACTIVE_LOCK = threading.Lock()


@contextmanager
def _active(request_id: str) -> Iterator[None]:
    with _ACTIVE_LOCK:
        _ACTIVE_RUNS[request_id] += 1
    try:
        yield
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_RUNS[request_id] -= 1
            if _ACTIVE_RUNS[request_id] <= 0:
                del _ACTIVE_RUNS[request_id]


def _is_active(request_id: str) -> bool:
    with _ACTIVE_LOCK:
        return _ACTIVE_RUNS[request_id] > 0


def next_window(last_end: str, today: str, max_window_days: int) -> dict[str, str] | None:
    """The inclusive window after ``last_end`` through ``today``, at most ``max_window_days``
    long; None when there is no later day yet."""
    start = date.fromisoformat(last_end) + timedelta(days=1)
    through = date.fromisoformat(today)
    if start > through or max_window_days < 1:
        return None
    end = min(through, start + timedelta(days=max_window_days - 1))
    return {"start": start.isoformat(), "end": end.isoformat()}


def _days(window: dict[str, str]) -> int:
    return (date.fromisoformat(window["end"]) - date.fromisoformat(window["start"])).days + 1


class _Judged(str):
    """A stand-in value for one planning pass: equal text means equal assertion *and* equal
    material attributes. It carries what the row really says."""

    actual: Any
    retracted: bool


class _MaterialLog:
    """A ``DatedRowLog`` that also compares a connector's declared ``material_attributes``.

    The log judges an observation unchanged on value and retraction alone. Here one whose
    declared attributes differ too is a different assertion, so it follows every rule a changed
    value follows (its own ``known_at``, a revision in place, a late arrival, ``keep_source``).

    Only keys where that can matter are planned differently: those with two releases or
    observations that agree on the value and differ in a declared attribute. They are planned by
    ``DatedRowLog.plan`` itself, on an in-memory log of their recorded releases whose values are
    replaced by ``_Judged`` ones; the planned rows then get their real values back. Everything
    else, and everything but ``plan`` and ``append``, is the wrapped log's own. ``plan`` writes
    nothing, and the result is an ordinary plan against the wrapped log's head."""

    def __init__(self, log: DatedRowLog, names: tuple[str, ...]):
        self._log = log
        self._names = names

    def __getattr__(self, name: str) -> Any:
        return getattr(self._log, name)

    def __len__(self) -> int:
        return len(self._log)

    def append(self, observations: Iterable[NewObservation], **options: Any) -> AppendResult:
        with self._log.locked():
            result = self.plan(observations, **options)
            self._log.write(result)
        return result

    def plan(
        self, observations: Iterable[NewObservation], *, recorded_at: str, **options: Any
    ) -> AppendResult:
        items = list(observations)
        try:
            affected = self._affected(items)
            if not affected:
                return self._log.plan(items, recorded_at=recorded_at, **options)
            # Also checks the clock and names the head the whole plan is made against.
            result = self._log.plan(
                [obs for obs in items if obs.key not in affected],
                recorded_at=recorded_at,
                **options,
            )
            judged = self._plan_judged(items, affected, recorded_at, options)
        except (ValueError, TypeError) as failure:
            invalid = _first_invalid(items, recorded_at)  # its place in the whole batch
            if invalid is None:
                raise
            raise invalid from failure
        result.unchanged += judged.unchanged
        result.corrections += judged.corrections
        # Both plans are in key order, and no key is in both.
        result.appended = sorted([*result.appended, *judged.appended], key=lambda row: row.key)
        for name in ("late_arrivals", "revised_in_place", "same_time_conflicts", "reasserted"):
            setattr(result, name, sorted([*getattr(result, name), *getattr(judged, name)]))
        return result

    def _affected(self, items: list[NewObservation]) -> dict[Any, list[DatedRow]]:
        """The recorded releases of each key the declared attributes can decide about."""
        by_key: dict[Any, list[NewObservation]] = {}
        for obs in items:
            by_key.setdefault(obs.key, []).append(obs)
        keys = sorted(by_key)
        priors = self._log._priors(by_key[key][0] for key in keys)
        found: dict[Any, list[DatedRow]] = {}
        for key in keys:
            recorded = priors(key)
            judged = {(self._assertion(r), self._material(r)) for r in (*recorded, *by_key[key])}
            if len(judged) > len({assertion for assertion, _material in judged}):
                found[key] = list(recorded)
        return found

    def _plan_judged(self, items, affected, recorded_at: str, options) -> AppendResult:
        texts: dict[Any, str] = {}

        def judge(row):
            same = (self._assertion(row), self._material(row))
            value = _Judged(texts.setdefault(same, str(len(texts))))
            value.actual, value.retracted = row.value, row.retracted
            return dataclasses.replace(row, value=value, retracted=False)

        # Never created on disk: planning only reads, and only ``write`` makes a file.
        path = self._log.path.with_name(self._log.path.name + ".material-plan")
        shadow = DatedRowLog(path, use_index=False)
        for recorded in affected.values():
            for row in recorded:
                shadow._index(judge(row))
        result = shadow.plan(
            [judge(obs) for obs in items if obs.key in affected],
            recorded_at=recorded_at,
            **options,
        )
        result.appended = [
            dataclasses.replace(row, value=row.value.actual, retracted=row.value.retracted)
            for row in result.appended
        ]
        return result

    @staticmethod
    def _assertion(row: DatedRow | NewObservation) -> tuple[bool, str, Any]:
        """Equal exactly when ``dated_rows._same_assertion`` holds: 1 is 1.0 but not True."""
        number = isinstance(row.value, int | float) and not isinstance(row.value, bool)
        return row.retracted, "number" if number else type(row.value).__name__, row.value

    def _material(self, row: DatedRow | NewObservation) -> tuple[str | None, ...]:
        named = dict(row.attributes)
        return tuple(named.get(name) for name in self._names)


def _ingest_log(cls: type[Connector], log: DatedRowLog) -> DatedRowLog | _MaterialLog:
    """``log``, comparing the attributes the connector class declares material (if any)."""
    names = getattr(cls, "material_attributes", ())
    if not isinstance(names, tuple) or not all(isinstance(name, str) for name in names):
        raise ConnectorError("material_attributes must be a tuple of attribute names")
    if SOURCE_TIME_ATTRIBUTE in names:  # the log adds it to re-stamped rows only
        raise ConnectorError(f"{SOURCE_TIME_ATTRIBUTE} cannot be a material attribute")
    return _MaterialLog(log, names) if names else log


class ResearchDataStore(LicencePolicyCommands, ExternalAgentStore):
    def __init__(self, state_dir: Path, *, storage: DatedDataStorage | None = None):
        super().__init__(state_dir)
        self.state_dir = Path(state_dir)
        self._storage = storage

    # -- who may do what ---------------------------------------------------------------------

    def _connect(self):
        return _connect(self.database_path)

    @staticmethod
    def _instance_org(live) -> None:
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Data belongs to the instance organization.")

    def _require(self, connection, live, scope: str) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot use the data API.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, scope)
        elif live["role"] != "human":
            raise Forbidden(f"A human or a {scope} agent is required.")

    def _require_owner(self, connection, live) -> None:
        if live.get("kind") == "worker" or live["role"] != "human":
            raise Forbidden("Only the instance owner runs an ingest or a cut.")
        self._instance_org(live)
        require_decision_actor(live, forbidden=Forbidden)
        if live.get("kind") == "local_owner":
            if live.get("parent_id") is not None or not owner_decision_label(
                live.get(AUTOMATION_KEY)
            ):
                raise Forbidden(
                    "A data run by the root owner credential must come from the desktop "
                    "(desktop-owner), the owner CLI (tessera-cli:*) or a human_session."
                )
        elif live.get("kind") != "human_session":
            raise Forbidden("A human_session of the instance owner is required.")
        if not _owner_rooted(connection, live["credential_id"]):
            raise Forbidden("Only the instance owner runs an ingest or a cut.")

    def _read(self, principal, scope: str = READ_SCOPE):
        connection = self._connect()
        live = self._actor(connection, principal)
        self._require(connection, live, scope)
        return connection, live

    # -- config and storage ------------------------------------------------------------------

    def _config(self):
        try:
            return load_data_config(self.state_dir)
        except DataConfigError as error:
            raise Conflict(f"data_config_invalid: {error}") from None

    def authorize(self, actor, level: str) -> str:
        """Public gate for plugin routes: ``read`` (data:read), ``propose`` (data:propose) or
        ``owner`` (the instance owner only). Returns the acting principal's id; raises
        Forbidden/Unauthorized exactly as the data API's own routes do."""
        if level not in {"read", "propose", "owner"}:
            raise ValueError("level is read, propose or owner")
        connection = self._connect()
        try:
            live = self._actor(connection, actor)
            if level == "owner":
                self._require_owner(connection, live)
            else:
                self._require(connection, live, READ_SCOPE if level == "read" else PROPOSE_SCOPE)
            return str(live.get("principal_id") or live.get("id") or live.get("credential_id"))
        finally:
            connection.close()

    def reads_as_owner(self, actor) -> bool:
        """Public read predicate for plugin routes: whether owner-only fields may be shown to
        this actor (``owner_reader``: the root owner credential or an owner-rooted
        ``human_session``, never a smoke approver). The automation label is not consulted. Not
        being the owner is False, never an error; an actor that is no longer live is refused as in
        ``authorize``, and a failed lookup is raised. It permits no decision: that is
        ``authorize(actor, "owner")``. Writes nothing."""
        connection = self._connect()
        try:
            return owner_reader(connection, self._actor(connection, actor))
        finally:
            connection.close()

    def authorize_fold_cuts(self, actor, level: str) -> str:
        """The fold-cut routes' gate (a route dependency, so a refusal comes before body
        validation): ``authorize(actor, level)``, then ``experiments:read`` for an agent."""
        principal_id = self.authorize(actor, level)
        connection = self._connect()
        try:
            live = self._actor(connection, actor)
            self._require_fold_plan(connection, live)
        finally:
            connection.close()
        return principal_id

    def _require_fold_plan(self, connection, live) -> None:
        if live["role"] == "agent":
            self._scope(connection, live, FOLD_CUT_PLAN_SCOPE)

    def data_config(self):
        """The operator's research-data config (Conflict ``data_not_configured`` or
        ``data_config_invalid``). Public for plugins; never returns secret values."""
        return self._require_config()

    def _require_config(self):
        config = self._config()
        if config is None:
            raise Conflict("data_not_configured: the operator has not configured research data")
        return config

    def storage(self) -> DatedDataStorage:
        if self._storage is not None:
            return self._storage
        return self._open_storage(self._require_config())

    def _open_storage(self, config) -> DatedDataStorage:
        """The configured provider's storage; local files when none is named.
        Fails closed with ``storage_unavailable``, never a silent local fallback."""
        if self._storage is not None:
            return self._storage
        return resolve_storage(self.state_dir, config)

    @staticmethod
    def _replicate(storage: DatedDataStorage, action: str, ident: str) -> dict[str, Any] | None:
        """Run a replicating storage's sync after a write; None for plain local files."""
        if not isinstance(storage, StorageReplication):
            return None
        if action == "ingest":
            return storage.sync_connector(ident)
        return storage.publish_cut(ident)

    def _sync_outcome(
        self, storage: DatedDataStorage, action: str, ident: str
    ) -> dict[str, Any] | None:
        """``_replicate`` as a recorded state. The rows or cut files are already durable
        locally, so a failed copy never fails the request that produced them."""
        try:
            synced = self._replicate(storage, action, ident)
        except (StorageUnavailable, OSError, ValueError) as error:
            text = str(error) if isinstance(error, StorageUnavailable) else type(error).__name__
            return {
                "ok": False,
                "error": text[:500],
                "retryable": bool(getattr(error, "retryable", False)),
            }
        return None if synced is None else {"ok": True, **synced}

    @staticmethod
    def _connector_class(connector_id: str) -> type[Connector]:
        for cid, cls, error in available_connectors():
            if cid == connector_id:
                if cls is None:
                    raise Conflict(f"connector_broken: {connector_id} failed to load ({error})")
                return cls
        raise Conflict(f"connector_unknown: no connector {connector_id!r} is installed")

    @staticmethod
    def _limits(cls: type[Connector], operator) -> ConnectorLimits:
        declared = cls.limits
        runs, window = declared.max_runs_per_day, declared.max_window_days
        if operator is not None:
            if operator.max_runs_per_day is not None:
                runs = min(runs, operator.max_runs_per_day)
            if operator.max_window_days is not None:
                window = min(window, operator.max_window_days)
        return ConnectorLimits(runs, window, declared.cost_cents_per_run)

    # -- reads -------------------------------------------------------------------------------

    def read_revision(self) -> str:
        """The data reads' revision (``as_of_cursor``): the data tables, the operator
        config, the installed connectors and every file under the data root."""
        path = self.state_dir / CONFIG_FILE
        config_bytes = path.read_bytes() if path.is_file() else b"-"
        root = getattr(self._storage, "root", None)
        if root is None:
            try:
                config = load_data_config(self.state_dir)
            except DataConfigError:
                config = None
            root = None if config is None else storage_root(self.state_dir, config)
        installed = json.dumps(
            [
                [cid, None if cls is None else str(cls.connector_version), error]
                for cid, cls, error in available_connectors()
            ],
            default=str,
        ).encode()
        # ADR 0345: the sealed-window set, computed once per revision; a lock moves the cursor.
        connection = self._connect()
        try:
            windows = sealed_windows.revision_bytes(connection)
        finally:
            connection.close()
        return domain_revision(
            self.database_path,
            DATA_DOMAIN,
            # The UTC day: ``suggested_next_window`` runs through today.
            extra=(config_bytes, installed, files_revision(root), windows, utc_now()[:10].encode()),
        )

    def list_storage(self, principal) -> dict[str, Any]:
        """Read only: discovered storage providers, their manifests and which one
        the operator config selects. Secret names only; no bucket, endpoint or value."""
        connection, _live = self._read(principal)
        connection.close()
        return describe_storage(self.state_dir, self._config())

    def list_connectors(self, principal) -> dict[str, Any]:
        connection, _live = self._read(principal)
        try:
            furthest = self._furthest_ingests(connection)
        finally:
            connection.close()
        today = utc_now()[:10]
        config = self._config()
        storage = None
        if config is not None:
            storage = self._open_storage(config)
        connectors = []
        for cid, cls, error in available_connectors():
            if cls is None:
                connectors.append({"connector_id": cid, "installed": True, "broken": error})
                continue
            operator = None if config is None else config.connectors.get(cid)
            model = cls.request_model
            has_log, storage_error = False, None
            if storage is not None:
                try:
                    has_log = storage.has_log(cid)
                except (StorageUnavailable, OSError) as failure:  # this connector's alone
                    has_log, storage_error = None, str(failure)[:300]
            limits = self._limits(cls, operator)
            suggested = None
            if cid in furthest:
                last_end, after = furthest[cid]
                suggested = next_window(last_end, today, limits.max_window_days)
                if suggested is not None:
                    suggested["after_request_id"] = after
            connectors.append(
                {
                    "connector_id": cid,
                    "installed": True,
                    "broken": None,
                    "connector_version": str(cls.connector_version),
                    "licence_label": cls.licence_label,
                    "licence_verification": "declared-not-legally-verified",
                    "known_at_basis": cls.known_at_basis,
                    "request_schema": None if model is None else model.model_json_schema(),
                    "secret_names": list(cls.secret_names),
                    "declared_limits": cls.limits.to_json(),
                    "limits": limits.to_json(),
                    "suggested_next_window": suggested,
                    "runnable": cls.runnable(),
                    "configured": operator is not None,
                    "has_log": has_log,
                    "storage_error": storage_error,
                }
            )
        return {
            "connectors": connectors,
            "configured": config is not None,
            "daily_cost_cents_max": None if config is None else config.daily_cost_cents_max,
        }

    @staticmethod
    def _furthest_ingests(connection) -> dict[str, tuple[str, str]]:
        """Per connector, the furthest window end a succeeded ingest reached and its request."""
        rows = connection.execute(
            """SELECT id, connector_id, json_extract(request_json, '$.window.end') AS last_end
               FROM research_data_requests
               WHERE org_id=? AND kind='ingest' AND status='succeeded'
               ORDER BY finished_at, id""",
            (LOCAL_ORG_ID,),
        ).fetchall()
        furthest: dict[str, tuple[str, str]] = {}
        for row in rows:
            try:
                last_end = date.fromisoformat(row["last_end"]).isoformat()
            except (TypeError, ValueError):
                continue
            if row["connector_id"] not in furthest or last_end >= furthest[row["connector_id"]][0]:
                furthest[row["connector_id"]] = (last_end, row["id"])
        return furthest

    def list_requests(self, principal, *, kind=None, status=None) -> dict[str, Any]:
        connection, _live = self._read(principal)
        try:
            rows = connection.execute(
                """SELECT * FROM research_data_requests WHERE org_id=?
                   AND (? IS NULL OR kind=?) AND (? IS NULL OR status=?)
                   ORDER BY created_at, id""",
                (LOCAL_ORG_ID, kind, kind, status, status),
            ).fetchall()
            return {"requests": [_row(row) for row in rows]}
        finally:
            connection.close()

    def get_request(self, principal, request_id: str) -> dict[str, Any]:
        connection, _live = self._read(principal)
        try:
            return _row(self._request_row(connection, request_id))
        finally:
            connection.close()

    @staticmethod
    def _request_row(connection, request_id: str):
        row = connection.execute(
            "SELECT * FROM research_data_requests WHERE id=? AND org_id=?",
            (request_id, LOCAL_ORG_ID),
        ).fetchone()
        if row is None:
            raise NotFound("Data request was not found.")
        return row

    def journal(self, principal, connector_id: str) -> dict[str, Any]:
        connection, _live = self._read(principal)
        connection.close()
        self._connector_class(connector_id)
        storage = self.storage()
        custody = storage.custody(connector_id)
        try:
            interrupted = interrupted_ingests(custody, storage.log(connector_id))
        except LogTampered as error:
            raise Conflict(f"log_tampered: {error}") from None
        return {
            "connector_id": connector_id,
            "ingests": custody.ingests(),
            "interrupted": interrupted,
            "repairs": custody.repairs(),
            "validations": custody.validations(),
            "raw_payloads": len(custody.index()),
        }

    def verify_log(self, principal, connector_id: str) -> dict[str, Any]:
        connection, _live = self._read(principal)
        connection.close()
        self._connector_class(connector_id)
        storage = self.storage()
        if not storage.has_log(connector_id):
            return {"connector_id": connector_id, "ok": True, "entries": 0, "head": None}
        try:
            log = storage.log(connector_id)
            log.verify_log()  # opening an indexed log parses only its new lines
        except LogTampered as error:
            return {"connector_id": connector_id, "ok": False, "problem": str(error)}
        return {
            "connector_id": connector_id,
            "ok": True,
            "entries": len(log),
            "head": log.head_digest,
            "knowable_through": log.knowable_through(),
            # An incomplete last line (a running or killed writer), not counted in entries;
            # the next ingest or cut repairs it.
            "torn_tail_bytes": log.torn_tail_bytes,
        }

    def sealed_windows_read(self, principal) -> dict[str, Any]:
        """ADR 0345: the connectors and inclusive UTC days locked plans seal, deduplicated.
        Only the instance owner (``owner_reader``, the read predicate experiment reads use)
        also sees each window's ``module_id`` and ``experiment_id``. ``installed`` says whether
        the connector id names a connector available now (``available_connectors``); a window
        on any other id seals nothing until such a connector exists, so a typo shows here.
        Unreadable windows answer ``state`` ``unreadable`` with ``plan_seal_unreadable`` (the
        owner's detail with experiment ids redacted; everyone else a fixed detail)."""
        from .plan_seals import PLAN_SEAL_UNREADABLE, PlanSealRefused, plan_sealed_windows

        connection, live = self._read(principal)
        try:
            owner = owner_reader(connection, live)
            try:
                windows = plan_sealed_windows(connection)
            except Exception as error:
                detail = sealed_windows.UNREADABLE_DETAIL
                if owner and isinstance(error, PlanSealRefused):
                    detail = _EXPERIMENT_ID.sub("an experiment", error.detail)
                return {
                    "windows": [],
                    "state": "unreadable",
                    "refusal": {"code": PLAN_SEAL_UNREADABLE, "detail": detail},
                }
        finally:
            connection.close()
        installed = {cid for cid, _cls, _error in available_connectors()}
        seen: set[tuple[Any, ...]] = set()
        listed: list[dict[str, Any]] = []
        for window in sorted(
            windows, key=lambda w: (w.connector_id, w.start, w.end, w.module_id, w.experiment_id)
        ):
            entry = {
                "connector_id": window.connector_id,
                "start": window.start,
                "end": window.end,
                "installed": window.connector_id in installed,
            }
            if owner:
                entry |= {"module_id": window.module_id, "experiment_id": window.experiment_id}
            ident = tuple(entry.values())
            if ident not in seen:
                seen.add(ident)
                listed.append(entry)
        return {"windows": listed, "state": "ok", "refusal": None}

    def cut_files(self, principal, request_id: str) -> dict[str, Any]:
        connection, _live = self._read(principal)
        try:
            row = _row(self._request_row(connection, request_id))
            windows = sealed_windows.read_windows(connection)
        finally:
            connection.close()
        if row["kind"] != "cut" or row["status"] != "succeeded":
            raise Conflict("cut_not_ready: the request is not an executed cut")
        if self._is_segmented(row):
            raise Conflict(
                "cut_too_large: a segmented cut has no inline export; adopt it into a project"
            )
        directory = self.storage().cut_directory(request_id)
        files = []
        total = 0
        for name in (CUT_MANIFEST, CUT_ROWS):
            content = (directory / name).read_bytes()
            total += len(content)
            if total > MAX_EXPORT_BYTES:
                raise Conflict("cut_too_large: dated-rows snapshots must be inline (16 MiB)")
            files.append({"relative_path": name, "size": len(content), "content": content})
        available_at = self._derive(files)
        self._check_export_window(windows, row["connector_id"], files[0]["content"])
        return {
            "request_id": request_id,
            "available_at": available_at,
            "files": [
                {
                    "relative_path": item["relative_path"],
                    "size": item["size"],
                    "sha256": _sha256(item["content"]),
                    "content": item["content"].decode("utf-8"),
                }
                for item in files
            ],
        }

    @staticmethod
    def _check_export_window(windows, connector_id: str, manifest_bytes: bytes) -> None:
        """ADR 0345: an executed cut leaves only when its manifest's verified ``event_bound``
        or ``event_floor`` clears every window sealing its connector (read after
        ``cut_available_at`` re-checked the rows against them). A claim that cannot be
        verified counts as unbounded."""
        if not any(window.connector_id == connector_id for window in windows):
            return
        try:
            kind = json.loads(manifest_bytes).get("kind")
            coverage = cut_event_coverage(manifest_bytes)
            floor = cut_event_floor(manifest_bytes)
        except (DatedRowError, ValueError, TypeError, AttributeError):
            kind, coverage, floor = None, None, None
        refused = sealed_windows.window_refusal(
            windows,
            connector_id=connector_id,
            kind=kind,
            event_bound=None if coverage is None else coverage[0],
            event_floor=floor,
        )
        if refused is not None:
            raise Conflict(refused)

    @staticmethod
    def _derive(files) -> str | None:
        by_name = {item["relative_path"]: item["content"] for item in files}
        try:
            return cut_available_at(by_name[CUT_MANIFEST], by_name.get(CUT_ROWS))
        except DatedRowError as error:
            raise Conflict(f"dated_rows_invalid: {error}") from None

    @staticmethod
    def _is_segmented(row: dict[str, Any]) -> bool:
        """Whether the executed request recorded a segmented (v2) cut manifest."""
        manifest = (row["result"] or {}).get("manifest")
        return isinstance(manifest, dict) and manifest.get("version") == CUT_VERSION_V2

    def cut_availability(self, principal, request_id: str) -> dict[str, Any]:
        """What admission will derive for this cut, and whether its log head is still in the
        connector's current chain (the cut came from this log, as far as files can show).

        A segmented cut is answered by ``_segmented_availability``, without its rows."""
        connection, live = self._read(principal)
        try:
            row = _row(self._request_row(connection, request_id))
            if row["kind"] == "cut" and row["status"] == "succeeded" and self._is_segmented(row):
                return self._segmented_availability(connection, live, row)
        finally:
            connection.close()
        exported = self.cut_files(principal, request_id)
        manifest = json.loads(exported["files"][0]["content"])
        connection = self._connect()
        try:
            row = _row(self._request_row(connection, request_id))
        finally:
            connection.close()
        log = self.storage().log(row["connector_id"])
        head = manifest.get("log_head")
        return {
            "request_id": request_id,
            "available_at": exported["available_at"],
            "kind": manifest.get("kind"),
            "as_of": manifest.get("as_of"),
            "known_through": manifest.get("known_through"),
            "row_count": manifest.get("row_count"),
            "log_head": head,
            "log_head_in_current_log": head in log.chain_heads() or head == "0" * 64,
            "availability": "declared-by-files-not-proven-by-control-plane",
        }

    def _segmented_availability(self, connection, live, row: dict[str, Any]) -> dict[str, Any]:
        """A segmented cut's availability from its manifest and the verification an adoption
        recorded; no segment is read, so the cut's size does not matter.

        Refused like the export: ``sealed_window_refused`` for a sealed connector, and
        ``dated_rows_invalid`` for a manifest that is not the recorded one. A cut no adoption
        has verified is ``dated_rows_invalid`` too, as at admission: proving it here would read
        every segment on a GET. The answer does not name the adopting snapshot, which may belong
        to a project the reader cannot see."""
        from . import research_cut_adoption as adoption

        request_id = row["id"]
        try:
            merged = adoption._merged_members(connection, self, [request_id])
        except adoption.CutAdoptionRefused as error:
            raise Conflict(f"dated_rows_invalid: {error.detail}") from None
        manifest = json.loads(merged.manifest_bytes)
        available_at = self._recorded_availability(connection, live, request_id, manifest)
        if available_at is None:
            raise Conflict(
                "dated_rows_invalid: the segmented cut has no verification record; adopt it first"
            )
        storage = self.storage()
        heads = []
        for connector_id, entry in sorted(manifest["log_heads"].items()):
            head = entry["log_head"]
            current = head == "0" * 64 or head in storage.log(connector_id).chain_heads()
            heads.append({"connector_id": connector_id, **entry, "in_current_log": current})
        return {
            "request_id": request_id,
            "available_at": available_at,
            "kind": manifest["kind"],
            "as_of": manifest["as_of"],
            "known_through": manifest["known_through"],
            "row_count": manifest["row_count"],
            # An executed cut has one connector; the list has the same shape for any number.
            "log_head": heads[0]["log_head"] if len(heads) == 1 else None,
            "log_head_in_current_log": all(head["in_current_log"] for head in heads),
            "log_heads": heads,
            "availability": "declared-by-files-not-proven-by-control-plane",
        }

    @staticmethod
    def _recorded_availability(
        connection, live, request_id: str, manifest: dict[str, Any]
    ) -> str | None:
        """The availability of an adopted snapshot that holds exactly this cut, or None.

        A record that lists the request is not enough: the snapshot must still pass admission's
        own check, and its manifest must state for this cut's connectors what the cut states."""
        from .availability import AvailabilityRefused, snapshot_available_at
        from .cut_manifest_reader import CutManifestUnreadable, read_cut_manifest
        from .research_cut_adoption import SHAPE_KEYS

        paths = {segment["path"] for segment in manifest["segments"]}

        def claims(stated: dict[str, Any]) -> dict[str, Any]:
            return {
                **{key: stated[key] for key in SHAPE_KEYS},
                "heads": {name: stated["log_heads"].get(name) for name in manifest["log_heads"]},
                "fields": {name: stated["fields"].get(name) for name in manifest["fields"]},
                "coverage": {
                    name: stated["row_date_coverage"]["by_source"].get(name)
                    for name in manifest["log_heads"]
                },
                "segments": [s for s in stated["segments"] if s["path"] in paths],
            }

        records = connection.execute(
            """SELECT v.snapshot_id FROM research_cut_verifications v
               JOIN source_snapshots s ON s.id = v.snapshot_id
               JOIN projects p ON p.id = s.project_id
               WHERE p.org_id=? AND EXISTS (
                   SELECT 1 FROM json_each(v.request_ids_json) WHERE value=?)
               ORDER BY v.verified_at DESC, v.snapshot_id""",
            (live["org_id"], request_id),
        ).fetchall()
        for (snapshot_id,) in records:
            try:
                available_at = snapshot_available_at(connection, snapshot_id)
                content = read_cut_manifest(connection, snapshot_id)
            except (AvailabilityRefused, CutManifestUnreadable):
                continue  # not proof; another adoption may be
            if content is not None and claims(json.loads(content)) == claims(manifest):
                return available_at
        return None

    def snapshot_availability(self, principal, snapshot_id: str) -> dict[str, Any]:
        from .availability import AvailabilityRefused, snapshot_available_at

        connection, live = self._read(principal)
        try:
            row = connection.execute(
                """SELECT s.id, s.project_id FROM source_snapshots s
                   JOIN projects p ON p.id = s.project_id WHERE s.id=? AND p.org_id=?""",
                (snapshot_id, live["org_id"]),
            ).fetchone()
            if row is None or (
                live["role"] == "agent" and row["project_id"] != live.get("project_id")
            ):
                raise NotFound("Snapshot was not found.")
            try:
                available_at = snapshot_available_at(connection, snapshot_id)
            except AvailabilityRefused as error:
                return {
                    "snapshot_id": snapshot_id,
                    "available_at": None,
                    "refused": error.code,
                    "detail": str(error),
                }
            return {
                "snapshot_id": snapshot_id,
                "available_at": available_at,
                "refused": None,
                "detail": None,
            }
        finally:
            connection.close()

    def check_availability(self, principal, spec_payload: dict[str, Any]) -> dict[str, Any]:
        """A dry run of admission's as-of check for a spec (nothing is stored).

        ``check_spec_availability`` stops before the plan's ``data_contract`` when the spec has
        no ``as_of``, so the contract is checked here. Submit and approve do not come through
        here: for such a spec this answer is stricter than theirs."""
        from .availability import AvailabilityRefused, check_spec_availability
        from .campaign_models import parse_spec
        from .data_contract_checks import check_spec
        from .research_modules import pinned_required_checks

        connection, _live = self._read(principal)
        try:
            try:
                spec = parse_spec(spec_payload)
            except (ValidationError, ValueError) as error:
                raise StoreError(f"spec does not validate: {error}") from None
            required = pinned_required_checks(spec)
            strict = "lookahead_reidentification" in required
            try:
                check_spec_availability(connection, spec, required)
                if spec.as_of is None:
                    check_spec(connection, spec)
            except AvailabilityRefused as error:
                return {
                    "admitted": False,
                    "strict": strict,
                    "code": error.code,
                    "detail": str(error),
                }
            return {"admitted": True, "strict": strict, "code": None, "detail": None}
        finally:
            connection.close()

    # -- proposals ---------------------------------------------------------------------------

    @staticmethod
    def _checked_ingest(cls: type[Connector], body: dict[str, Any], limit: int) -> dict[str, Any]:
        """The stored form of an ingest, after every check that needs no network."""
        if not cls.runnable() or cls.request_model is None:
            raise Conflict(
                f"connector_not_runnable: {body['connector_id']} has no control-API runner"
            )
        try:
            request = cls.request_model.model_validate(body["request"]).model_dump(mode="json")
        except ValidationError as error:
            raise Conflict(f"ingest_request_invalid: {_first_error(error)}") from None
        _refuse_secret_names(request)
        window = body["window"]
        if window["start"] > window["end"]:
            raise StoreError("window.start must not be after window.end")
        try:
            days = _days(window)
        except ValueError:
            raise StoreError("window.start and window.end must be real days") from None
        if days > limit:
            raise Conflict(f"ingest_window_too_long: at most {limit} days")
        return {
            "connector_id": body["connector_id"],
            "request": request,
            "window": window,
            "full_file": bool(body.get("full_file", False)),
        }

    def propose_ingest(self, principal, key, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require(connection, live, PROPOSE_SCOPE)
            cls = self._connector_class(body["connector_id"])
            stored = self._checked_ingest(cls, body, cls.limits.max_window_days)
            return 201, self._insert(connection, live, "ingest", stored)

        return self._mutate(principal, key, "POST", "/data/ingests", _digest(body), command)

    def propose_cut(self, principal, key, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require(connection, live, PROPOSE_SCOPE)
            self._connector_class(body["connector_id"])
            stored = {k: v for k, v in body.items() if v is not None}
            if "fold_cut" in stored:
                raise StoreError("fold_cut is stamped only by the fold-cut builder")
            if stored["kind"] == "as_of_cut" and "as_of" not in stored:
                raise StoreError("an as_of cut needs as_of")
            if stored["kind"] == "log_export" and set(stored) - {"connector_id", "kind"}:
                raise StoreError("a log export takes only connector_id")
            if stored.get("format") == "inline":
                del stored["format"]  # the default; only a segmented cut records its format
            if "event_bound" in stored:
                try:
                    check_event_bound(stored["event_bound"])
                except DatedRowError as error:
                    raise StoreError(str(error)) from None
            if "event_floor" in stored:
                try:
                    check_event_floor(stored["event_floor"], stored.get("event_bound"))
                except DatedRowError as error:
                    raise StoreError(str(error)) from None
            sealed_windows.check_request(connection, stored)
            return 201, self._insert(connection, live, "cut", stored)

        return self._mutate(principal, key, "POST", "/data/cuts", _digest(body), command)

    # -- cut adoption ------------------------------------------------------------------------

    def adopt_cuts(self, principal, key, payload: dict[str, Any]):
        """Store executed segmented cuts as one snapshot (``research_cut_adoption``): 201 when
        created, 200 when the project already holds a snapshot of exactly these cuts.

        The segments are read before the write transaction. What that raises is raised again
        inside the command, so a same-key retry is still answered from its record and a refused
        caller is recorded as for every other command."""
        from . import research_cut_adoption as adoption

        body = dict(payload)
        prepared: adoption.PreparedAdoption | None = None
        failure: StoreError | None = None
        try:
            self.authorize(principal, "owner")
            connection = self._connect()
            try:
                prepared = adoption.prepare_adoption(connection, self, body["request_ids"])
            finally:
                connection.close()
        except StoreError as error:
            failure = error

        def command(connection, live):
            self._require_owner(connection, live)
            if failure is not None:
                raise failure
            adopted = adoption.adopt_cuts(
                connection,
                self,
                live,
                request_ids=body["request_ids"],
                project_id=body["project_id"],
                data_class={"data_class": body["data_class"]},
                prepared=prepared,
            )
            if adopted["created"]:
                self._label_adopted(connection, live, adopted)
            return (201 if adopted["created"] else 200), adopted

        return self._mutate(principal, key, "POST", "/data/cuts/adopt", _digest(body), command)

    def _label_adopted(self, connection, live, adopted: dict[str, Any]) -> None:
        """Record the licensed labels the adopted manifest declares as the new snapshot's own
        labels. A snapshot composed from it holds the manifest under another path, where
        ``cut_source_labels`` does not look, but inherits these. A label that cannot be stored
        is recorded as ``unknown-lineage``, which is licensed too."""
        from . import license_labels
        from .licensed_inputs import cut_source_labels
        from .licensed_labels import is_licensed_label

        snapshot_id, now = adopted["id"], adopted["created_at"]
        licensed = {
            label
            for label in cut_source_labels(connection, snapshot_id)
            if is_licensed_label(label)
        }
        if not licensed:
            return
        try:
            labels = license_labels.add_snapshot_labels(
                connection, live, snapshot_id, licensed, now
            )["labels"]
        except ValueError:
            kept = sorted(
                label
                for label in licensed - license_labels.RESERVED
                if license_labels.valid_label(label)
            )[: license_labels.MAX_LABELS - 1]
            labels = sorted({*kept, license_labels.UNKNOWN_LINEAGE})
            # ``add_snapshot_labels`` takes no computed marker; written as composition does.
            connection.execute(
                "INSERT INTO snapshot_license_labels VALUES (?,?,?,?,?,?,?)",
                (
                    snapshot_id,
                    live["org_id"],
                    adopted["project_id"],
                    json.dumps(labels),
                    1,
                    live["id"],
                    now,
                ),
            )
        self._event(
            connection,
            live,
            adopted["project_id"],
            None,
            "snapshot.license_labels_added",
            1,
            {"snapshot_id": snapshot_id, "added": labels, "labels": labels, "revision": 1},
        )

    # -- fold cuts (ADR 0342) ----------------------------------------------------------------

    def _fold_cut_facts(self, connection, live, body: dict[str, Any]) -> dict[str, Any]:
        """Read every fact the builder derives from, in refusal order: the locks (404), the
        connectors, the plan (``plan_unresolvable``), the sessions pin, each lock as a policy
        fold, then the sessions against each lock. The first failure wins."""
        from . import fold_cut_builder as builder
        from .availability import _lock_window, plan_first_test_day
        from .gate_evidence_splits import SplitLockMixin, verified_lock_members
        from .plan_enforcement import plan_enforcement_problem
        from .research_checks import RequiredCheckRefused
        from .research_split_checks import declared_split_policy, declared_test_input_tail
        from .score_terms import ScoreTermsRefused, plan_pinned_inputs
        from .split_policy import KIND, lock_policy_record, walk_forward_lock_problem

        lock_rows = [
            SplitLockMixin._lock(connection, live, lock_id) for lock_id in body["split_lock_ids"]
        ]
        try:
            connectors = builder.request_connectors(body.get("connector_id"), body)
        except builder.FoldCutRefused as error:
            raise Conflict(str(error)) from None
        coverage_starts = {
            name: getattr(self._connector_class(name), "coverage_start", None)
            for name in connectors
        }
        module_id = body["module_id"]
        try:
            declared = declared_split_policy(connection, module_id)
            tail = declared_test_input_tail(connection, module_id)
            first_test_day = plan_first_test_day(connection, module_id)
            pinned = plan_pinned_inputs(connection, module_id)
            if len(declared["holdout_window"]) != 2:
                raise ValueError("the declared sealed window is not two UTC days")
            for day in (*declared["holdout_window"], first_test_day):
                if not isinstance(day, str) or not _DAY_RE.fullmatch(day):
                    raise ValueError(
                        "the declared sealed window and first test day must be UTC days"
                    )
                date.fromisoformat(day)
        except (RequiredCheckRefused, ScoreTermsRefused, Conflict, ValueError) as error:
            detail = str(error)
            prefix = f"{FOLD_CUT_PLAN_UNRESOLVABLE}: "
            if detail.startswith(prefix):
                detail = detail[len(prefix) :]
            raise Conflict(f"{prefix}{detail[:300]}") from None
        # The cuts would look built to a contract the builder does not apply yet.
        unenforced = plan_enforcement_problem(connection, module_id, declared=declared)
        if unenforced is not None:
            raise Conflict(": ".join(unenforced))
        sessions = body["sessions"]
        roles = builder.ordered_roles(body.get("roles"))
        try:
            builder.check_pin(sessions, body["sessions_pin"], pinned)
            if len({row["project_id"] for row in lock_rows}) > 1:
                raise builder.FoldCutRefused(
                    builder.FOLD_CUT_LOCK_NOT_POLICY_FOLD,
                    "the split locks belong to more than one project",
                )
            locks = []
            for row in lock_rows:
                lock_id = row["id"]
                members = verified_lock_members(connection, lock_id)
                refused = None
                if members is None:
                    refused = "it is missing or altered"
                else:
                    record = lock_policy_record(members)
                    problem = walk_forward_lock_problem(
                        members,
                        required_embargo_sessions=declared["embargo_sessions"],
                        required_label_horizon=declared["label_horizon_sessions"],
                        holdout_window=declared["holdout_window"],
                    )
                    if record.get("kind") != KIND:
                        refused = "it is not a purged walk-forward fold"
                    elif problem is not None:
                        refused = f"{problem[0]}: {problem[1]}"
                    elif not members.get("train"):
                        refused = "the fold has no train keys"
                if refused is None:
                    try:
                        window = _lock_window(connection, lock_id, "fold-cuts")
                    except Conflict as error:
                        window, refused = None, str(error)
                    if refused is None and window is None:
                        refused = "it is not a policy fold"
                if refused is not None:
                    raise builder.FoldCutRefused(
                        builder.FOLD_CUT_LOCK_NOT_POLICY_FOLD, f"split lock {lock_id}: {refused}"
                    )
                builder.check_lock_tail(lock_id, record, None if tail is None else tail[0])
                locks.append(
                    {
                        "lock_id": lock_id,
                        "membership_digest": row["membership_digest"],
                        "members": members,
                        "record": record,
                        "train_end": window[0][1],
                        "test_end": window[1][1],
                    }
                )
            builder.check_sessions(
                sessions,
                locks,
                roles=roles,
                holdout_window=declared["holdout_window"],
                pre_test_last=body.get("pre_test_last"),
            )
        except builder.FoldCutRefused as error:
            raise Conflict(str(error)) from None
        return {
            "policy": {
                "holdout_window": tuple(declared["holdout_window"]),
                "label_horizon_sessions": declared["label_horizon_sessions"],
                "first_test_day": first_test_day,
                "test_input_tail_days": None if tail is None else tail[0],
            },
            "locks": locks,
            "data_contract": declared["data_contract"],
            "coverage_starts": coverage_starts,
        }

    def _derive_fold_cuts(self, connection, live, body: dict[str, Any]) -> dict[str, Any]:
        from . import fold_cut_builder as builder

        facts = self._fold_cut_facts(connection, live, body)
        try:
            derived = builder.derive(
                connector_id=body.get("connector_id"),
                module_id=body["module_id"],
                sessions=body["sessions"],
                sessions_pin=body["sessions_pin"],
                policy=facts["policy"],
                locks=facts["locks"],
                request=body,
                data_contract=facts["data_contract"],
                coverage_starts=facts["coverage_starts"],
            )
        except builder.FoldCutRefused as error:
            raise Conflict(str(error)) from None
        # ADR 0345: the set is refused whole when any derived cut meets a sealed window. The
        # windows are read once for the whole set.
        windows = sealed_windows.read_windows(connection)
        for cut in derived["cuts"]:
            sealed_windows.check_request(
                connection, builder.stored_request(derived, cut, body), windows=windows
            )
        return derived

    @staticmethod
    def _fold_cut_out(derived: dict[str, Any]) -> dict[str, Any]:
        return {
            "plan_digest": derived["plan_digest"],
            "sessions_sha256": derived["sessions_sha256"],
            "cuts": derived["cuts"],
        }

    def plan_fold_cuts(self, principal, payload: dict[str, Any]) -> dict[str, Any]:
        """Dry run: derive the set and store nothing (no row, no idempotency, no audit)."""
        connection, live = self._read(principal)
        try:
            self._require_fold_plan(connection, live)
            derived = self._derive_fold_cuts(connection, live, dict(payload))
            return {**self._fold_cut_out(derived), "requests": None}
        finally:
            connection.close()

    def propose_fold_cuts(self, principal, key, payload: dict[str, Any]):
        """Derive the set and insert one ordinary ``cut`` request per cut, all in one
        transaction or none. Execution stays the owner's ``execute`` per request."""
        from . import fold_cut_builder as builder

        body = dict(payload)

        def command(connection, live):
            self._require(connection, live, PROPOSE_SCOPE)
            self._require_fold_plan(connection, live)
            derived = self._derive_fold_cuts(connection, live, body)
            stored_rows = [builder.stored_request(derived, cut, body) for cut in derived["cuts"]]
            for stored in stored_rows:
                try:
                    check_event_bound(stored["event_bound"])
                    if "event_floor" in stored:
                        check_event_floor(stored["event_floor"], stored["event_bound"])
                except DatedRowError as error:
                    raise Conflict(f"{FOLD_CUT_PLAN_UNRESOLVABLE}: {error}") from None
            requests = [self._insert(connection, live, "cut", stored) for stored in stored_rows]
            return 201, {**self._fold_cut_out(derived), "requests": requests}

        return self._mutate(principal, key, "POST", "/data/fold-cuts", _digest(body), command)

    def fold_cut_set(self, principal, plan_digest: str) -> dict[str, Any]:
        """The verifying read of a proposed set, from its stored requests and results only."""
        from .fold_cut_builder import read_set

        connection, _live = self._read(principal)
        try:
            rows = connection.execute(
                """SELECT * FROM research_data_requests WHERE org_id=? AND kind='cut'
                   AND json_extract(request_json, '$.fold_cut.plan_digest')=?
                   ORDER BY created_at, id""",
                (LOCAL_ORG_ID, plan_digest),
            ).fetchall()
        finally:
            connection.close()
        if not rows:
            raise NotFound("Fold-cut set was not found.")
        return read_set([_row(row) for row in rows])

    def _insert(self, connection, live, kind: str, stored: dict[str, Any]) -> dict[str, Any]:
        request_id = "dreq_" + uuid.uuid4().hex
        now = utc_now()
        digest = _digest({"id": request_id, "kind": kind, "request": stored})
        connection.execute(
            """INSERT INTO research_data_requests (id, kind, connector_id, request_json,
                request_digest, status, org_id, created_at, created_by, created_credential_id)
               VALUES (?,?,?,?,?,'proposed',?,?,?,?)""",
            (
                request_id,
                kind,
                stored["connector_id"],
                json.dumps(stored, sort_keys=True, separators=(",", ":")),
                digest,
                LOCAL_ORG_ID,
                now,
                live["id"],
                live.get("credential_id"),
            ),
        )
        _audit(
            connection,
            f"research_data.{kind}_proposed",
            "allowed",
            live["id"],
            {"request_id": request_id, "connector_id": stored["connector_id"]},
            now,
        )
        return _row(self._request_row(connection, request_id))

    # -- owner decisions ---------------------------------------------------------------------

    def reject(self, principal, key, request_id: str, payload: dict[str, Any]):
        return self._close(principal, key, request_id, payload, "reject")

    def withdraw(self, principal, key, request_id: str, payload: dict[str, Any]):
        return self._close(principal, key, request_id, payload, "withdraw")

    def _close(self, principal, key, request_id, payload, verb):
        body = dict(payload)

        def command(connection, live):
            row = self._request_row(connection, request_id)
            if verb == "withdraw" and row["created_by"] == live["id"]:
                self._require(connection, live, PROPOSE_SCOPE)
            else:
                self._require_owner(connection, live)
            self._pending(row, body)
            now = utc_now()
            connection.execute(
                """UPDATE research_data_requests SET status='rejected', approval_class=?,
                   decided_at=?, decided_by=?, rationale=? WHERE id=?""",
                (
                    "withdrawn" if verb == "withdraw" else decision_class(live),
                    now,
                    live["id"],
                    body.get("rationale"),
                    request_id,
                ),
            )
            _audit(
                connection,
                f"research_data.{verb}",
                "denied",
                live["id"],
                {"request_id": request_id},
                now,
            )
            return 200, _row(self._request_row(connection, request_id))

        return self._mutate(
            principal, key, "POST", f"/data/requests/{request_id}/{verb}", _digest(body), command
        )

    @staticmethod
    def _pending(row, body) -> None:
        if row["status"] != "proposed":
            raise Conflict("data_request_not_pending: the request was already decided")
        if body.get("expected_request_digest") != row["request_digest"]:
            raise Conflict("data_request_digest_stale: expected_request_digest does not match")

    def _configured(self, connector_id: str):
        """(config, the connector's operator entry, its class), or the Conflict that says why."""
        config = self._require_config()
        operator = config.connectors.get(connector_id)
        if operator is None:
            raise Conflict("connector_not_configured: the operator config does not list it")
        return config, operator, self._connector_class(connector_id)

    def _secrets(self, connector_id: str, operator, cls: type[Connector]) -> dict[str, str]:
        """The connector's secret values, read before anything is marked, fetched or spent."""
        try:
            return resolve_secrets(self.state_dir, operator.secrets, cls.secret_names)
        except DataConfigError as error:
            raise Conflict(f"connector_secret_unavailable: {connector_id}: {error}") from None

    @staticmethod
    def _check_cost(connection, config, limits: ConnectorLimits, today: str) -> None:
        """Every download of the day counts: runs (failed ones too) and validations."""
        if not limits.cost_cents_per_run:
            return
        runs = connection.execute(
            """SELECT coalesce(sum(cost_cents), 0) FROM research_data_requests
               WHERE started_at IS NOT NULL AND substr(started_at,1,10)=?""",
            (today,),
        ).fetchone()[0]
        validations = connection.execute(
            """SELECT coalesce(sum(json_extract(payload_json, '$.cost_cents')), 0)
               FROM operator_audit_events
               WHERE org_id=? AND event_type='research_data.validate'
               AND substr(created_at,1,10)=?""",
            (LOCAL_ORG_ID, today),
        ).fetchone()[0]
        if runs + validations + limits.cost_cents_per_run > config.daily_cost_cents_max:
            raise Conflict("ingest_cost_limited: the declared cost would pass daily_cost_cents_max")

    def run_ingest(self, principal, key, request_id: str, payload: dict[str, Any]):
        """Owner: check limits, mark running (short transaction), run, record the outcome."""
        body = dict(payload)
        prepared: dict[str, Any] = {}

        def command(connection, live):
            self._require_owner(connection, live)
            row = self._request_row(connection, request_id)
            if row["kind"] != "ingest":
                raise Conflict("data_request_kind_mismatch: not an ingest request")
            self._pending(row, body)
            self._sweep_interrupted(connection, live["id"])
            request = json.loads(row["request_json"])
            config, operator, cls = self._configured(row["connector_id"])
            limits = self._limits(cls, operator)
            if _days(request["window"]) > limits.max_window_days:
                raise Conflict(f"ingest_window_too_long: at most {limits.max_window_days} days")
            today = utc_now()[:10]
            # The operator's limit counts running and succeeded runs. The connector's declared
            # one protects the vendor, so it also counts a failed run, unless its report shows
            # that no vendor response arrived. A replay downloads nothing and counts to neither.
            spent, reached = connection.execute(
                """SELECT coalesce(sum(status != 'failed'), 0),
                          coalesce(sum(status != 'failed' OR coalesce(json_extract(
                              result_json,'$.vendor_response_received'),1) != 0), 0)
                   FROM research_data_requests
                   WHERE kind='ingest' AND started_at IS NOT NULL AND substr(started_at,1,10)=?
                   AND connector_id=? AND json_extract(request_json,'$.replay_of') IS NULL""",
                (today, row["connector_id"]),
            ).fetchone()
            for runs, limit in (
                (spent, limits.max_runs_per_day),
                (reached, cls.limits.max_runs_per_day),
            ):
                if runs >= limit:
                    raise Conflict(
                        f"ingest_rate_limited: {row['connector_id']} may run "
                        f"{limit} times per UTC day"
                    )
            other = connection.execute(
                """SELECT id FROM research_data_requests WHERE org_id=? AND kind='ingest'
                   AND status='running' AND connector_id=? AND id!=? LIMIT 1""",
                (LOCAL_ORG_ID, row["connector_id"], request_id),
            ).fetchone()
            if other is not None:
                raise Conflict(
                    f"ingest_already_running: {row['connector_id']} is running {other['id']}"
                )
            self._check_cost(connection, config, limits, today)
            secrets = self._secrets(row["connector_id"], operator, cls)
            prepared.update(
                cls=cls,
                settings=dict(operator.settings),
                secrets=secrets,
                request=request,
                storage=self._open_storage(config),
            )
            now = utc_now()
            connection.execute(
                """UPDATE research_data_requests SET status='running', approval_class=?,
                   decided_at=?, decided_by=?, rationale=?, started_at=?, cost_cents=?
                   WHERE id=?""",
                (
                    decision_class(live),
                    now,
                    live["id"],
                    body.get("rationale"),
                    now,
                    limits.cost_cents_per_run,
                    request_id,
                ),
            )
            _audit(
                connection,
                "research_data.ingest_run",
                "allowed",
                live["id"],
                {"request_id": request_id, "connector_id": row["connector_id"]},
                now,
            )
            return 200, _row(self._request_row(connection, request_id))

        with _active(request_id):
            status, response = self._mutate(
                principal, key, "POST", f"/data/ingests/{request_id}/run", _digest(body), command
            )
            if not prepared:  # a replay: the run already happened (read the request)
                return status, response
            return 200, self._execute_ingest(request_id, prepared)

    def _execute_ingest(self, request_id: str, prepared: dict[str, Any]) -> dict[str, Any]:
        """Run the vendor ingest, or the replay of ``request["replay_of"]`` from custody."""
        secrets = prepared.pop("secrets")
        request = prepared["request"]
        storage = prepared["storage"]
        connector_id = request["connector_id"]
        # Until ``ingest`` is called nothing can have reached the vendor.
        before_fetch: dict[str, Any] = {"vendor_response_received": False}
        try:
            connector = prepared["cls"].from_operator(prepared["settings"], secrets)
            provenance_of(connector)
            files = {
                "log": _ingest_log(prepared["cls"], storage.log(connector_id)),
                "custody": storage.custody(connector_id),
                "redact": tuple(secrets.values()),
            }
            if "replay_of" in request:  # never contacts the vendor, so ``before_fetch`` holds
                done = replay_ingest(connector, ingest_id=request["replay_of"], **files)
            else:
                before_fetch = {}
                done = ingest(
                    connector,
                    {**request["request"], "window": request["window"]},
                    full_file=request["full_file"],
                    **files,
                )
            report = done.to_json()
            status = "failed" if report["status"] == "halted" else "succeeded"
            if status == "succeeded":
                synced = self._sync_outcome(storage, "ingest", connector_id)
                if synced is not None:
                    report["storage_sync"] = synced
        except StorageUnavailable as error:
            report = {"status": "halted", "error": str(error)[:500], **before_fetch}
            status = "failed"
        except Exception as error:  # noqa: BLE001 - whatever failed, never stay ``running``
            report, status = {**_halted(error, secrets), **before_fetch}, "failed"
        return self._finish(request_id, status, report)

    def validate_connector(self, principal, connector_id: str, key, payload: dict[str, Any]):
        """Owner: fetch and check an ingest and write no row (no request row, no run slot).

        The payloads and a ``validated`` journal entry are kept, so ``replay_connector`` can
        write the rows without a second download. A connector that declares a cost pays it
        here too: it is audited with the call and counts towards ``daily_cost_cents_max``. A
        same-key retry fetches nothing and returns the ``started`` record; the journal's
        ``validations`` holds the outcome under its ``ingest_id``."""
        body = {**payload, "connector_id": connector_id}
        prepared: dict[str, Any] = {}

        def command(connection, live):
            self._require_owner(connection, live)
            config, operator, cls = self._configured(connector_id)
            limits = self._limits(cls, operator)
            request = self._checked_ingest(cls, body, limits.max_window_days)
            now = utc_now()
            self._check_cost(connection, config, limits, now[:10])
            secrets = self._secrets(connector_id, operator, cls)
            ingest_id = uuid.uuid4().hex
            prepared.update(
                cls=cls,
                settings=dict(operator.settings),
                secrets=secrets,
                request=request,
                storage=self._open_storage(config),
                ingest_id=ingest_id,
            )
            _audit(
                connection,
                "research_data.validate",
                "allowed",
                live["id"],
                {
                    "connector_id": connector_id,
                    "cost_cents": limits.cost_cents_per_run,
                    "ingest_id": ingest_id,
                },
                now,
            )
            return 200, {
                "connector_id": connector_id,
                "ingest_id": ingest_id,
                "status": "started",
                "report": None,
            }

        path = f"/data/connectors/{connector_id}/validate"
        status, response = self._mutate(principal, key, "POST", path, _digest(body), command)
        if not prepared:
            return status, response
        secrets, storage = prepared["secrets"], prepared["storage"]
        request = prepared["request"]
        try:
            connector = prepared["cls"].from_operator(prepared["settings"], secrets)
            report = validate_ingest(
                connector,
                {**request["request"], "window": request["window"]},
                log=_ingest_log(prepared["cls"], storage.log(connector_id)),
                custody=storage.custody(connector_id),
                full_file=request["full_file"],
                redact=tuple(secrets.values()),
                ingest_id=prepared["ingest_id"],
            ).to_json()
        except StorageUnavailable:
            raise
        except (ConnectorError, DatedRowError, ValueError, OSError) as error:
            report = _halted(error, secrets)
        return 200, {**response, "status": report["status"], "report": report}

    def replay_connector(self, principal, connector_id: str, key, payload: dict[str, Any]):
        """Owner: write the rows of an earlier download from custody. No vendor request, run
        slot or cost. Recorded as an ordinary ingest request whose ``request`` names the
        download as ``replay_of``. ``payload`` picks the download by ``ingest_id`` or by its
        exact ``request`` and ``window``; with neither, the newest complete one."""
        body = {name: value for name, value in payload.items() if value is not None}
        self.authorize(principal, "owner")
        config, operator, cls = self._configured(connector_id)
        storage = self._open_storage(config)
        wanted = None
        if "request" in body:
            checked = {**body, "connector_id": connector_id}
            asked = self._checked_ingest(cls, checked, cls.limits.max_window_days)
            wanted = {**asked["request"], "window": asked["window"]}
        # Before the write transaction: a replicating storage may read its journal remotely.
        try:
            entry = find_download(
                storage.custody(connector_id),
                connector_id,
                request=wanted,
                ingest_id=body.get("ingest_id"),
            )
            public = dict(entry["request"])
            stored = {
                "connector_id": connector_id,
                "window": public.pop("window"),
                "request": public,
                "full_file": bool(entry.get("full_file")),
                "replay_of": entry["ingest_id"],
            }
        except StorageUnavailable:
            raise
        except ConnectorError as error:
            raise Conflict(f"connector_replay_unavailable: {str(error)[:300]}") from None
        except (KeyError, TypeError, ValueError, OSError):
            raise Conflict(
                "connector_replay_unavailable: the journal cannot be read, or the entry names "
                "no request and window"
            ) from None
        prepared: dict[str, Any] = {}
        request_ids: list[str] = []

        def command(connection, live):
            self._require_owner(connection, live)
            secrets = self._secrets(connector_id, operator, cls)
            row = self._insert(connection, live, "ingest", stored)
            now = utc_now()
            connection.execute(
                """UPDATE research_data_requests SET status='running', approval_class=?,
                   decided_at=?, decided_by=?, rationale=?, started_at=? WHERE id=?""",
                (decision_class(live), now, live["id"], body.get("rationale"), now, row["id"]),
            )
            _audit(
                connection,
                "research_data.ingest_replay",
                "allowed",
                live["id"],
                {
                    "connector_id": connector_id,
                    "replay_of": stored["replay_of"],
                    "request_id": row["id"],
                },
                now,
            )
            prepared.update(
                cls=cls,
                settings=dict(operator.settings),
                secrets=secrets,
                request=stored,
                storage=storage,
            )
            request_ids.append(row["id"])
            return 200, _row(self._request_row(connection, row["id"]))

        path = f"/data/connectors/{connector_id}/replay"
        status, response = self._mutate(principal, key, "POST", path, _digest(body), command)
        if not prepared:
            return status, response
        with _active(request_ids[0]):
            return 200, self._execute_ingest(request_ids[0], prepared)

    def sweep_interrupted_running(
        self, *, max_age_seconds: int = DEFAULT_STALE_SECONDS
    ) -> list[str]:
        """Close requests a dead process left ``running``; returns their ids.

        Liveness rule: a request is taken for dead when this process is not executing it and it
        started at least ``max_age_seconds`` ago. The database does not say which process runs a
        request, so a younger one may belong to a live sibling (the API next to an owner CLI)
        and is left alone. A swept request is ``failed`` with ``error`` ``interrupted``. Its
        result does not say whether the vendor answered, so it still counts towards the
        connector's declared limit. Rows an interrupted ingest already wrote stay.

        ``run_ingest`` and ``execute_cut`` do the same in their own transaction. Nothing is
        swept while control state is held after a restore."""
        if max_age_seconds < MIN_STALE_SECONDS:
            raise StoreError(f"max_age_seconds must be at least {MIN_STALE_SECONDS}")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            recovery = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
            swept: list[str] = []
            if recovery is not None and recovery["state"] == "active":
                swept = self._sweep_interrupted(connection, None, max_age_seconds)
            connection.execute("COMMIT")
            return swept
        finally:
            connection.close()

    def _sweep_interrupted(
        self, connection, actor: str | None, max_age_seconds: int = DEFAULT_STALE_SECONDS
    ) -> list[str]:
        now = utc_now()
        rows, _active_ids = self._stale_running(connection, now, max_age_seconds)
        report = {"status": "halted", "error": "interrupted"}
        self._close_running(connection, rows, report, "research_data.run_interrupted", actor, now)
        return [row["id"] for row in rows]

    @staticmethod
    def _stale_running(
        connection, now: str, max_age_seconds: int, connector_id: str | None = None
    ) -> tuple[list[Any], list[str]]:
        """Running requests of at least that age: (those to close, ids this process executes)."""
        running = connection.execute(
            """SELECT * FROM research_data_requests WHERE org_id=? AND status='running'
               AND (? IS NULL OR connector_id=?) ORDER BY started_at, id""",
            (LOCAL_ORG_ID, connector_id, connector_id),
        ).fetchall()
        old = [row for row in running if _age(row["started_at"], now) >= max_age_seconds]
        active = [row["id"] for row in old if _is_active(row["id"])]
        return [row for row in old if row["id"] not in active], active

    @staticmethod
    def _close_running(connection, rows, report, event: str, actor: str | None, now: str) -> None:
        for row in rows:
            connection.execute(
                """UPDATE research_data_requests SET status='failed', finished_at=?,
                   result_json=? WHERE id=? AND status='running'""",
                (now, json.dumps(report, sort_keys=True), row["id"]),
            )
            _audit(
                connection,
                event,
                "allowed",
                actor,
                {"connector_id": row["connector_id"], "request_id": row["id"]},
                now,
            )

    def clear_stale_running(
        self,
        principal,
        key: str | None = None,
        *,
        request_id: str | None = None,
        connector_id: str | None = None,
        max_age_seconds: int = DEFAULT_STALE_SECONDS,
    ) -> dict[str, Any]:
        """Owner: close requests a dead process left ``running`` (they become ``failed``).

        Without ``request_id``, every running request started at least ``max_age_seconds`` ago
        (of ``connector_id`` when given). A named request is closed whatever its age. A request
        this process is executing is never closed: named, it is refused; otherwise it is listed
        under ``active``. Rows an interrupted ingest already wrote stay; see the journal's
        ``interrupted``."""
        if max_age_seconds < MIN_STALE_SECONDS:
            raise StoreError(f"max_age_seconds must be at least {MIN_STALE_SECONDS}")
        body = {
            "connector_id": connector_id,
            "max_age_seconds": max_age_seconds,
            "request_id": request_id,
        }

        def command(connection, live):
            self._require_owner(connection, live)
            now = utc_now()
            if request_id is not None:
                row = self._request_row(connection, request_id)
                if connector_id is not None and row["connector_id"] != connector_id:
                    raise NotFound("Data request was not found.")
                if row["status"] != "running":
                    raise Conflict("data_request_not_running: the request is not running")
                if _is_active(request_id):
                    raise Conflict("data_request_active: this service is still executing it")
                rows, active = [row], []
            else:
                rows, active = self._stale_running(connection, now, max_age_seconds, connector_id)
            report = {
                "status": "halted",
                "error": "cleared_stale_running",
                "cleared_by": live["id"],
            }
            event = "research_data.stale_run_cleared"
            self._close_running(connection, rows, report, event, live["id"], now)
            return 200, {"cleared": [row["id"] for row in rows], "active": active}

        _status, response = self._mutate(
            principal,
            key or uuid.uuid4().hex,
            "POST",
            "/data/requests/clear-stale",
            _digest(body),
            command,
        )
        return response

    def resync_connector(
        self, principal, connector_id: str, key: str | None = None
    ) -> dict[str, Any]:
        """Owner: copy the connector's local log and custody to the replicating storage again
        (no vendor call, no run slot, no cost). A failure is ``storage_unavailable``, as for
        any storage read. A replay of ``key`` is audited once but copies again: the sync itself
        is idempotent, and its answer is always the current state."""
        self.authorize(principal, "owner")
        self._connector_class(connector_id)
        storage = self.storage()
        root = getattr(storage, "root", None)
        # The working copy only: a remote log is nothing to sync from.
        local = storage if root is None else LocalDatedDataStorage(root)
        if not local.has_log(connector_id) and not local.custody(connector_id).journal():
            raise Conflict(f"connector_log_missing: {connector_id} has no local log to sync")

        def command(connection, live):
            self._require_owner(connection, live)
            _audit(
                connection,
                "research_data.resync",
                "allowed",
                live["id"],
                {"connector_id": connector_id},
                utc_now(),
            )
            return 200, {"connector_id": connector_id}

        path = f"/data/connectors/{connector_id}/resync"
        self._mutate(principal, key or uuid.uuid4().hex, "POST", path, _digest({}), command)
        try:
            if local.has_local_custody(connector_id):
                # A remote log is append-only: part of a killed batch must not reach it.
                recover_log(local.log(connector_id), local.custody(connector_id))
            synced = self._replicate(storage, "ingest", connector_id)
        except (OSError, ValueError) as error:
            raise StorageUnavailable(
                f"the local copy of {connector_id} cannot be read ({type(error).__name__})"
            ) from None
        if synced is None:  # plain local files: there is no second copy to update
            synced = {"skipped": "local_storage"}
        return {"connector_id": connector_id, "storage_sync": {"ok": True, **synced}}

    def resync_cut(
        self, principal, connector_id: str, cut_id: str, key: str | None = None
    ) -> dict[str, Any]:
        """Owner: publish an executed cut's local files to the replicating storage again, after
        a cut whose ``storage_publish`` failed (no vendor call, and the cut is not rebuilt).

        Only a succeeded cut of this connector whose local files are still the ones it
        recorded. The sealed-window check is repeated: publishing is a way out (ADR 0345).
        Success is recorded in the cut request's ``storage_sync`` and ``storage_publish``; a
        failure is ``storage_unavailable`` and leaves them as they were. A replay of ``key``
        is checked in full and publishes again, as ``resync_connector`` does."""
        self.authorize(principal, "owner")
        self._connector_class(connector_id)
        storage = self.storage()

        def checked(connection) -> dict[str, Any]:
            row = _row(self._request_row(connection, cut_id))
            if row["connector_id"] != connector_id:
                raise NotFound("Data request was not found.")
            if row["kind"] != "cut":
                raise Conflict("data_request_kind_mismatch: not a cut request")
            if row["status"] != "succeeded":
                raise Conflict("cut_not_ready: the request is not an executed cut")
            sealed_windows.check_request(connection, row["request"])
            return row

        connection = self._connect()
        try:
            row = checked(connection)
        finally:
            connection.close()
        self._check_local_cut(storage, cut_id, row["result"]["manifest"])

        def command(connection, live):
            self._require_owner(connection, live)
            checked(connection)
            _audit(
                connection,
                "research_data.resync",
                "allowed",
                live["id"],
                {"connector_id": connector_id, "request_id": cut_id},
                utc_now(),
            )
            return 200, {"connector_id": connector_id, "cut_id": cut_id}

        path = f"/data/connectors/{connector_id}/resync"
        body = {"cut_id": cut_id}
        self._mutate(principal, key or uuid.uuid4().hex, "POST", path, _digest(body), command)
        try:
            published = self._replicate(storage, "cut", cut_id)
        except (OSError, ValueError) as error:
            raise StorageUnavailable(
                f"the local copy of {cut_id} cannot be read ({type(error).__name__})"
            ) from None
        if published is None:  # plain local files: no copy was made, so record nothing
            state = {"ok": True, "skipped": "local_storage"}
        else:
            state = {"ok": True, **published}
            self._record_publish(cut_id, state)
        return {"connector_id": connector_id, "cut_id": cut_id, "storage_sync": state}

    @staticmethod
    def _check_local_cut(storage: DatedDataStorage, cut_id: str, manifest: Any) -> None:
        """The working copy holds exactly the recorded cut. A remote cut file is write-once, so
        a damaged one must never be published. A segmented cut's rows are its segments, each
        read and hashed here."""
        root = getattr(storage, "root", None)
        local = storage if root is None else LocalDatedDataStorage(root)
        directory = local.cut_directory(cut_id)
        segmented = isinstance(manifest, dict) and manifest.get("version") == CUT_VERSION_V2
        try:
            same = json.loads((directory / CUT_MANIFEST).read_bytes()) == manifest
            if same and segmented:
                store = local.segment_store()
                for segment in manifest["segments"]:
                    for _lines in _segment_lines(store, segment):
                        pass
            elif same:
                same = _sha256((directory / CUT_ROWS).read_bytes()) == manifest["rows_sha256"]
        except SegmentStoreError as error:  # not there, or a link or directory in its place
            raise Conflict(f"cut_files_missing: {cut_id}: {error}") from None
        except FileNotFoundError:
            raise Conflict(f"cut_files_missing: {cut_id} has no local files to publish") from None
        except (OSError, ValueError):
            same = False
        except (KeyError, TypeError):
            if not segmented:
                raise
            same = False
        if not same:
            raise Conflict(f"cut_files_changed: the local files of {cut_id} are not its cut")

    def _record_publish(self, cut_id: str, state: dict[str, Any]) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = _row(self._request_row(connection, cut_id))["result"]
            result["storage_sync"] = result["storage_publish"] = state
            connection.execute(
                """UPDATE research_data_requests SET result_json=?
                   WHERE id=? AND kind='cut' AND status='succeeded'""",
                (json.dumps(result, sort_keys=True), cut_id),
            )
            connection.execute("COMMIT")
        finally:
            connection.close()

    def _finish(self, request_id: str, status: str, result: dict[str, Any]) -> dict[str, Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE research_data_requests SET status=?, finished_at=?, result_json=?
                   WHERE id=? AND status='running'""",
                (status, utc_now(), json.dumps(result, sort_keys=True), request_id),
            )
            connection.execute("COMMIT")
            return _row(self._request_row(connection, request_id))
        finally:
            connection.close()

    def execute_cut(self, principal, key, request_id: str, payload: dict[str, Any]):
        body = dict(payload)
        prepared: dict[str, Any] = {}

        def command(connection, live):
            self._require_owner(connection, live)
            row = self._request_row(connection, request_id)
            if row["kind"] != "cut":
                raise Conflict("data_request_kind_mismatch: not a cut request")
            self._pending(row, body)
            self._sweep_interrupted(connection, live["id"])
            cls = self._connector_class(row["connector_id"])
            # ADR 0345: re-checked here; a refusal leaves the request ``proposed``.
            sealed_windows.check_request(connection, json.loads(row["request_json"]))
            prepared.update(
                request=json.loads(row["request_json"]), cls=cls, storage=self.storage()
            )
            now = utc_now()
            connection.execute(
                """UPDATE research_data_requests SET status='running', approval_class=?,
                   decided_at=?, decided_by=?, rationale=?, started_at=? WHERE id=?""",
                (decision_class(live), now, live["id"], body.get("rationale"), now, request_id),
            )
            _audit(
                connection,
                "research_data.cut_executed",
                "allowed",
                live["id"],
                {"request_id": request_id, "connector_id": row["connector_id"]},
                now,
            )
            return 200, _row(self._request_row(connection, request_id))

        with _active(request_id):
            status, response = self._mutate(
                principal, key, "POST", f"/data/cuts/{request_id}/execute", _digest(body), command
            )
            if not prepared:
                return status, response
            return 200, self._execute_cut(request_id, prepared)

    def _execute_cut(self, request_id: str, prepared: dict[str, Any]) -> dict[str, Any]:
        request, storage = prepared["request"], prepared["storage"]
        try:
            log = storage.log(request["connector_id"])
            local = getattr(storage, "has_local_custody", None)
            if local is not None and local(request["connector_id"]):
                # A cut must not carry the part of a batch a killed ingest left behind.
                recover_log(log, storage.custody(request["connector_id"]))
            cls = prepared["cls"]
            sources = [_cut_source(cls)]
            directory = storage.cut_directory(request_id)
            segmented = request.get("format") == "segmented"
            if request["kind"] == "log_export":
                manifest = write_log_export(log, directory, sources=sources)
            elif segmented:
                result = _write_segmented(log, directory, storage.segment_store(), request, sources)
            else:
                manifest = write_cut(
                    log,
                    directory,
                    as_of=request["as_of"],
                    mode=request.get("mode", "latest"),
                    recorded_by=request.get("recorded_by"),
                    sources=sources,
                    fields=request.get("fields"),
                    entities=request.get("entities"),
                    event_bound=request.get("event_bound"),
                    event_floor=request.get("event_floor"),
                )
            if not segmented:
                files = [
                    {"relative_path": name, "content": (directory / name).read_bytes()}
                    for name in (CUT_MANIFEST, CUT_ROWS)
                ]
                result = {
                    "manifest": manifest,
                    "available_at": cut_available_at(files[0]["content"], files[1]["content"]),
                }
                if "event_bound" in manifest:
                    result["event_bound"] = manifest["event_bound"]
                    result["row_date_coverage"] = manifest["row_date_coverage"]
                if "event_floor" in manifest:
                    result["event_floor"] = manifest["event_floor"]
                if "fold_cut" in request:
                    result["field_last_dates"] = field_last_event_dates(files[1]["content"])
            published = self._sync_outcome(storage, "cut", request_id)
            if published is not None:
                # ``storage_publish`` is the cut's established name for the same state.
                result["storage_sync"] = result["storage_publish"] = published
            status_text = "succeeded"
        except StorageUnavailable as error:
            result, status_text = {"error": str(error)[:500]}, "failed"
        except Exception as error:  # noqa: BLE001 - whatever failed, never stay ``running``
            result, status_text = {"error": f"{type(error).__name__}: {error}"[:500]}, "failed"
        return self._finish(request_id, status_text, result)


def _halted(error: Exception, secrets: dict[str, str]) -> dict[str, Any]:
    text = f"{type(error).__name__}: {error}"
    for value in secrets.values():
        text = text.replace(value, "[redacted]")
    return {"status": "halted", "error": text[:500]}


def _age(started_at: str | None, now: str) -> float:
    """Seconds since ``started_at``; a time that cannot be read counts as very old."""

    def instant(text: str) -> datetime:
        value = datetime.fromisoformat(text)
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    try:
        return (instant(now) - instant(started_at or "")).total_seconds()
    except ValueError:
        return float("inf")


def _cut_source(cls: type[Connector]):
    from .dated_rows import CutSource

    return CutSource(cls.connector_id, cls.licence_label, cls.known_at_basis)


def _write_segmented(
    log: DatedRowLog,
    directory: Path,
    store: SegmentStore,
    request: dict[str, Any],
    sources: list[Any],
) -> dict[str, Any]:
    """Write the requested segmented cut and return its recorded result. The cut is never held
    in memory: its rows are read again, as a stream, only to date ``last_key_fields``."""
    from .dated_rows_segments import write_segmented_cut

    manifest = write_segmented_cut(
        log,
        directory,
        store=store,
        as_of=request["as_of"],
        mode=request.get("mode", "latest"),
        recorded_by=request.get("recorded_by"),
        sources=sources,
        fields=request.get("fields"),
        entities=request.get("entities"),
        event_bound=request.get("event_bound"),
        event_floor=request.get("event_floor"),
    )
    result = {"manifest": manifest, "available_at": manifest["as_of"]}
    for name in ("event_bound", "row_date_coverage", "event_floor"):
        if manifest[name] is not None:
            result[name] = manifest[name]
    if request.get("fold_cut", {}).get("last_key_fields"):
        latest: dict[str, str] = {}
        for segment in manifest["segments"]:
            for lines in _segment_lines(store, segment):
                for name, day in field_last_event_dates(lines).items():
                    latest[name] = max(day, latest.get(name, day))
        result["field_last_dates"] = dict(sorted(latest.items()))
    return result


def _segment_lines(store: SegmentStore, segment: dict[str, Any]) -> Iterator[bytes]:
    """A segment's whole lines, about 1 MiB at a time. ``DatedRowError`` at the end when the
    bytes read are not the manifest's; ``SegmentStoreError`` when there is no such file."""
    digest, size = hashlib.sha256(), 0
    with store.open(segment["sha256"]) as handle:
        while lines := b"".join(handle.readlines(1024 * 1024)):
            digest.update(lines)
            size += len(lines)
            yield lines
    if (digest.hexdigest(), size) != (segment["sha256"], segment["size"]):
        raise DatedRowError(f"segment {segment['sha256']} does not hold its bytes")


def _sha256(content: bytes) -> str:
    import hashlib

    return hashlib.sha256(content).hexdigest()


def _first_error(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first.get("loc", ()))
    return f"{where}: {first.get('msg', 'invalid')}"[:200]


def _refuse_secret_names(value: Any, path: str = "") -> None:
    from .connector_kit import secret_like

    if isinstance(value, dict):
        for name, item in value.items():
            if secret_like(str(name)):
                raise Conflict(
                    f"ingest_request_invalid: {path}{name} looks like a secret; vendor keys "
                    "are operator secret refs, never part of a request"
                )
            _refuse_secret_names(item, f"{path}{name}.")
    elif isinstance(value, list):
        for item in value:
            _refuse_secret_names(item, path)


__all__ = [
    "FOLD_CUT_PLAN_SCOPE",
    "PROPOSE_SCOPE",
    "READ_SCOPE",
    "ResearchDataStore",
    "create_research_data_schema",
]
