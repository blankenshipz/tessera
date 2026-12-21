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

A run is checked against the connector's declared limits, narrowed by the operator config
(``research-data.json``): runs per day, window length, and declared cost against
``daily_cost_cents_max``. A connector must be listed in the operator config to run at all.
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

import json
import re
import sqlite3
import uuid
from datetime import date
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
    ingest,
    interrupted_ingests,
    provenance_of,
)
from .dated_data_store import DatedDataStorage
from .dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    DatedRowError,
    LogTampered,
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


def _days(window: dict[str, str]) -> int:
    return (date.fromisoformat(window["end"]) - date.fromisoformat(window["start"])).days + 1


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
            extra=(config_bytes, installed, files_revision(root), windows),
        )

    def list_storage(self, principal) -> dict[str, Any]:
        """Read only: discovered storage providers, their manifests and which one
        the operator config selects. Secret names only; no bucket, endpoint or value."""
        connection, _live = self._read(principal)
        connection.close()
        return describe_storage(self.state_dir, self._config())

    def list_connectors(self, principal) -> dict[str, Any]:
        connection, _live = self._read(principal)
        connection.close()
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
                    "limits": self._limits(cls, operator).to_json(),
                    "runnable": cls.runnable(),
                    "configured": operator is not None,
                    "has_log": bool(storage is not None and storage.has_log(cid)),
                }
            )
        return {
            "connectors": connectors,
            "configured": config is not None,
            "daily_cost_cents_max": None if config is None else config.daily_cost_cents_max,
        }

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
        except LogTampered as error:
            return {"connector_id": connector_id, "ok": False, "problem": str(error)}
        return {
            "connector_id": connector_id,
            "ok": True,
            "entries": len(log),
            "head": log.head_digest,
            "knowable_through": log.knowable_through(),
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

    def cut_availability(self, principal, request_id: str) -> dict[str, Any]:
        """What admission will derive for this cut, and whether its log head is still in the
        connector's current chain (the cut came from this log, as far as files can show)."""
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
        """A dry run of admission's as-of check for a spec (nothing is stored)."""
        from .availability import AvailabilityRefused, check_spec_availability
        from .campaign_models import parse_spec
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

    def propose_ingest(self, principal, key, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require(connection, live, PROPOSE_SCOPE)
            cls = self._connector_class(body["connector_id"])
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
            limit = cls.limits.max_window_days
            if _days(window) > limit:
                raise Conflict(f"ingest_window_too_long: at most {limit} days")
            stored = {
                "connector_id": body["connector_id"],
                "request": request,
                "window": window,
                "full_file": bool(body.get("full_file", False)),
            }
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

    # -- fold cuts (ADR 0342) ----------------------------------------------------------------

    def _fold_cut_facts(self, connection, live, body: dict[str, Any]) -> dict[str, Any]:
        """Read every fact the builder derives from, in refusal order: the locks (404), the
        connector, the plan (``plan_unresolvable``), the sessions pin, each lock as a policy
        fold, then the sessions against each lock. The first failure wins."""
        from . import fold_cut_builder as builder
        from .availability import _lock_window, plan_first_test_day
        from .gate_evidence_splits import SplitLockMixin, verified_lock_members
        from .research_checks import RequiredCheckRefused
        from .research_split_checks import declared_split_policy, declared_test_input_tail
        from .score_terms import ScoreTermsRefused, plan_pinned_inputs
        from .split_policy import KIND, lock_policy_record, walk_forward_lock_problem

        lock_rows = [
            SplitLockMixin._lock(connection, live, lock_id) for lock_id in body["split_lock_ids"]
        ]
        self._connector_class(body["connector_id"])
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
        }

    def _derive_fold_cuts(self, connection, live, body: dict[str, Any]) -> dict[str, Any]:
        from . import fold_cut_builder as builder

        facts = self._fold_cut_facts(connection, live, body)
        try:
            derived = builder.derive(
                connector_id=body["connector_id"],
                module_id=body["module_id"],
                sessions=body["sessions"],
                sessions_pin=body["sessions_pin"],
                policy=facts["policy"],
                locks=facts["locks"],
                request=body,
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
            request = json.loads(row["request_json"])
            config = self._require_config()
            operator = config.connectors.get(row["connector_id"])
            if operator is None:
                raise Conflict("connector_not_configured: the operator config does not list it")
            cls = self._connector_class(row["connector_id"])
            limits = self._limits(cls, operator)
            if _days(request["window"]) > limits.max_window_days:
                raise Conflict(f"ingest_window_too_long: at most {limits.max_window_days} days")
            today = utc_now()[:10]
            runs = connection.execute(
                """SELECT count(*) FROM research_data_requests
                   WHERE kind='ingest' AND started_at IS NOT NULL AND substr(started_at,1,10)=?
                   AND connector_id=?""",
                (today, row["connector_id"]),
            ).fetchone()[0]
            if runs >= limits.max_runs_per_day:
                raise Conflict(
                    f"ingest_rate_limited: {row['connector_id']} may run "
                    f"{limits.max_runs_per_day} times per UTC day"
                )
            total = connection.execute(
                """SELECT coalesce(sum(cost_cents), 0) FROM research_data_requests
                   WHERE started_at IS NOT NULL AND substr(started_at,1,10)=?""",
                (today,),
            ).fetchone()[0]
            if limits.cost_cents_per_run and (
                total + limits.cost_cents_per_run > config.daily_cost_cents_max
            ):
                raise Conflict(
                    "ingest_cost_limited: the declared cost would pass daily_cost_cents_max"
                )
            try:
                secrets = resolve_secrets(self.state_dir, operator.secrets, cls.secret_names)
            except DataConfigError as error:
                raise Conflict(f"connector_secret_unavailable: {error}") from None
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

        status, response = self._mutate(
            principal, key, "POST", f"/data/ingests/{request_id}/run", _digest(body), command
        )
        if not prepared:  # a replay: the run already happened (read the request)
            return status, response
        return 200, self._execute_ingest(request_id, prepared)

    def _execute_ingest(self, request_id: str, prepared: dict[str, Any]) -> dict[str, Any]:
        secrets = prepared.pop("secrets")
        request = prepared["request"]
        storage = prepared["storage"]
        connector_id = request["connector_id"]
        try:
            connector = prepared["cls"].from_operator(prepared["settings"], secrets)
            provenance_of(connector)
            report = ingest(
                connector,
                {**request["request"], "window": request["window"]},
                log=storage.log(connector_id),
                custody=storage.custody(connector_id),
                full_file=request["full_file"],
                redact=tuple(secrets.values()),
            ).to_json()
            status = "failed" if report["status"] == "halted" else "succeeded"
            if status == "succeeded":
                try:
                    synced = self._replicate(storage, "ingest", connector_id)
                except StorageUnavailable as error:
                    report["storage_sync"] = {"ok": False, "error": str(error)[:500]}
                    status = "failed"
                else:
                    if synced is not None:
                        report["storage_sync"] = {"ok": True, **synced}
        except StorageUnavailable as error:
            report, status = {"status": "halted", "error": str(error)[:500]}, "failed"
        except (ConnectorError, DatedRowError, ValueError, OSError) as error:
            text = f"{type(error).__name__}: {error}"
            for value in secrets.values():
                text = text.replace(value, "[redacted]")
            report, status = {"status": "halted", "error": text[:500]}, "failed"
        return self._finish(request_id, status, report)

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

        status, response = self._mutate(
            principal, key, "POST", f"/data/cuts/{request_id}/execute", _digest(body), command
        )
        if not prepared:
            return status, response
        request, storage = prepared["request"], prepared["storage"]
        try:
            log = storage.log(request["connector_id"])
            cls = prepared["cls"]
            sources = [_cut_source(cls)]
            directory = storage.cut_directory(request_id)
            if request["kind"] == "log_export":
                manifest = write_log_export(log, directory, sources=sources)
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
            published = self._replicate(storage, "cut", request_id)
            if published is not None:
                result["storage_publish"] = {"ok": True, **published}
            status_text = "succeeded"
        except StorageUnavailable as error:
            result, status_text = {"error": str(error)[:500]}, "failed"
        except (DatedRowError, ValueError, OSError) as error:
            result, status_text = {"error": f"{type(error).__name__}: {error}"[:500]}, "failed"
        return 200, self._finish(request_id, status_text, result)


def _cut_source(cls: type[Connector]):
    from .dated_rows import CutSource

    return CutSource(cls.connector_id, cls.licence_label, cls.known_at_basis)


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
