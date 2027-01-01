"""Explicit SQLite persistence for the local control plane."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path
from typing import Any

from . import control_stall
from .approval_trust import (
    AUTOMATION_KEY,
    CAMPAIGN_DELEGATION_KEY,
    DECISION_EVENT_TYPES,
    DELEGATION_KEY,
    OWNER_DELEGATION_KEY,
    decision_provenance,
    require_decision_actor,
)
from .connection_reuse import checkout
from .migrations import LATEST_SCHEMA_VERSION, migrate_database, plan_digest
from .sqlite_diagnostics import (
    caller_site,
    log_connection_pragmas_once,
    log_if_slow,
    log_wal_size_if_large,
)

SCHEMA_VERSION = LATEST_SCHEMA_VERSION
DATABASE_NAME = "tessera.sqlite3"
OWNER_HEADER_NAME = "owner.header"
LOCAL_ORG_ID = "org_local"
_EVENT_LINEAGE: ContextVar[tuple[str, str] | None] = ContextVar("event_lineage", default=None)
_LOG = logging.getLogger(__name__)


class StoreError(Exception):
    """Base class for errors that can safely reach an API client."""


class NotFound(StoreError):
    pass


class Conflict(StoreError):
    pass


# Hard bound on a worker credential's total life, enforced at renewal (issue is <=24 h).
MAX_WORKER_CREDENTIAL_LIFETIME = timedelta(days=7)
MAX_PERSON_CREDENTIAL_LIFETIME = timedelta(days=7)


class Forbidden(StoreError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Credential expiry requires an offset.")
    return parsed.astimezone(UTC)


def _utc_string(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# The owner's bind/release of a live agent's name (``agent_talk.HOST_EVENT``, ADR 0256).
AGENT_HOST_BOUND_EVENT = "agent.host_bound"


def _bound_agent_host(connection: sqlite3.Connection, agent: dict[str, Any]) -> bool:
    """True when the owner's latest bind or release of some agent name in the agent
    credential's own project names this principal (ADR 0337): renewable in place."""
    return (
        connection.execute(
            """SELECT 1 FROM events e WHERE e.org_id=? AND e.project_id=? AND e.event_type=?
            AND json_extract(e.payload_json,'$.host_principal_id')=?
            AND NOT EXISTS (SELECT 1 FROM events later WHERE later.org_id=e.org_id
                AND later.project_id=e.project_id AND later.event_type=e.event_type
                AND json_extract(later.payload_json,'$.agent')
                    =json_extract(e.payload_json,'$.agent')
                AND later.cursor>e.cursor)
            LIMIT 1""",
            (agent["org_id"], agent["project_id"], AGENT_HOST_BOUND_EVENT, agent["id"]),
        ).fetchone()
        is not None
    )


# ``subject_kind`` of an owner decision request that only points to an MCP call approval.
MCP_CALL_SUBJECT = "mcp_call"
# Such a request ``r``, unless the approval it points to is this reader's to decide. The parameter
# is the reader's principal. See ``Store._hidden_requests``.
_HIDDEN_MCP_REQUEST = f"""(r.subject_kind='{MCP_CALL_SUBJECT}'
    AND NOT EXISTS (SELECT 1 FROM mcp_call_approvals a
        WHERE a.owner_decision_request_id=r.request_id
        AND a.org_id=r.org_id AND a.project_id=r.project_id
        AND a.required_approver_id=?))"""
# Any event of such a request. Only the first one names the subject, so the request is looked up.
_HIDDEN_REQUEST_EVENT = f"""(events.event_type >= 'owner_decision.'
    AND events.event_type < 'owner_decision/'
    AND EXISTS (SELECT 1 FROM owner_decision_requests r
        WHERE r.request_id=json_extract(events.payload_json,'$.request_id')
        AND r.org_id=events.org_id AND r.project_id=events.project_id
        AND {_HIDDEN_MCP_REQUEST}))"""
# An ``mcp.`` event that is neither a grant this reader gave nor an approval that is theirs to
# decide. Both parameters are the reader's principal. See ``Store._hidden_events``.
_HIDDEN_MCP_EVENT = """(events.event_type >= 'mcp.' AND events.event_type < 'mcp/'
    AND NOT (events.event_type IN ('mcp.grant_created', 'mcp.grant_revoked')
        AND EXISTS (SELECT 1 FROM mcp_grants g
            WHERE g.grant_id=json_extract(events.payload_json,'$.grant_id')
            AND g.org_id=events.org_id AND g.project_id=events.project_id
            AND g.delegating_user_id=?))
    AND NOT (events.event_type IN ('mcp.call_approval_requested', 'mcp.call_approval_decided')
        AND EXISTS (SELECT 1 FROM mcp_call_approvals a
            WHERE a.approval_id=json_extract(events.payload_json,'$.approval_id')
            AND a.org_id=events.org_id AND a.project_id=events.project_id
            AND a.required_approver_id=?)))"""


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _lstat_is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _database_path(state_dir: Path) -> Path:
    return state_dir / DATABASE_NAME


# How long an official control connection waits out another writer's lock before raising
# "database is locked". A transient control write lock has been observed to last about 30 s
# (a runner tick or campaign cancel holding the rollback journal), so 10 s turned it into
# failed heartbeats and readiness errors. Connections never change the journal mode: it is
# stored in the file and only the offline ``tessera db journal-mode`` switch changes it
# (db_journal.py). Backups are always written in rollback-journal mode (recovery.py), whatever
# the live file uses. Intentionally non-blocking paths (compaction, recovery probes) keep their
# own busy_timeout=0 and are not affected.
CONTROL_BUSY_TIMEOUT_SECONDS = 45

# In WAL mode the log is checkpointed into the database by the committing connection once it
# holds this many pages (SQLite's default, set explicitly). A reader's snapshot pins the frames
# after its start, so while a long read runs the log grows by what is written meanwhile; once
# no reader needs it the next checkpoint lets the log restart and it is truncated back to
# CONTROL_JOURNAL_SIZE_LIMIT_BYTES instead of keeping its high-water size on disk. Both are
# per-connection settings and change nothing in rollback-journal mode.
CONTROL_WAL_AUTOCHECKPOINT_PAGES = 1000
CONTROL_JOURNAL_SIZE_LIMIT_BYTES = 64 << 20

# In rollback-journal mode a writer whose dirty pages outgrow the page cache (default 2 MiB,
# about 500 pages) spills them into the database file in mid-transaction, which takes the
# EXCLUSIVE lock and locks every reader out until COMMIT; readers otherwise only wait during
# COMMIT itself. A writer may keep up to this many pages (about 32 MiB at 4 KiB pages) before it
# spills (ADR 0267). Not a multiple of 256 on purpose: SQLite also uses the value's low 8 bits
# as the on/off test, so 256, 4096 or 8192 would disable spilling altogether (8 or 16 would not).
CONTROL_CACHE_SPILL_PAGES = 8191

# A caller that must not sit in a SQLite lock wait (the Salad live check's keepalive: its guardian
# beat may not wait behind another writer) lowers the wait for the connections it opens. A
# Python timer (SIGALRM) cannot interrupt a lock wait inside the C library, so the busy timeout
# itself is the bound. Lowering only: the override can never raise the wait above the default,
# and the journal mode is unchanged. A lock past the bound raises ``sqlite3.OperationalError``
# ("database is locked"), which callers already treat as a transient stall.
_LOCK_WAIT_SECONDS: ContextVar[float | None] = ContextVar("control_lock_wait", default=None)

# How long a request refused by the route access layer may wait for a lock to record that
# refusal. The caller's 403 waits for it, so it must not hold a request thread for the default.
ROUTE_DENIAL_LOCK_WAIT_SECONDS = 2


@contextmanager
def bounded_lock_wait(seconds: float) -> Iterator[None]:
    """Cap the SQLite lock wait of every control connection opened inside this block."""
    if not 0 < seconds <= CONTROL_BUSY_TIMEOUT_SECONDS:
        raise ValueError("lock wait must be positive and within the control default")
    current = _LOCK_WAIT_SECONDS.get()
    token = _LOCK_WAIT_SECONDS.set(seconds if current is None else min(current, seconds))
    try:
        yield
    finally:
        _LOCK_WAIT_SECONDS.reset(token)


def _connect(database_path: Path) -> sqlite3.Connection:
    """A control connection for one caller, who closes it.

    It may be one this thread used and closed before, which saves parsing the schema again; it
    otherwise behaves like a new one, except for SQL functions such as ``last_insert_rowid()``
    before its first write (see ``connection_reuse``)."""
    require_sqlite_runtime()
    override = _LOCK_WAIT_SECONDS.get()
    wait = CONTROL_BUSY_TIMEOUT_SECONDS if override is None else override
    connection = checkout(database_path, "control", wait, partial(_open, database_path, wait))
    log_wal_size_if_large(database_path)
    return connection


def _open(database_path: Path, wait: float, check_same_thread: bool) -> sqlite3.Connection:
    connection = sqlite3.connect(
        database_path,
        timeout=wait,
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(wait * 1000)}")
        connection.execute(f"PRAGMA cache_spill = {CONTROL_CACHE_SPILL_PAGES}")
        connection.execute(f"PRAGMA wal_autocheckpoint = {CONTROL_WAL_AUTOCHECKPOINT_PAGES}")
        connection.execute(f"PRAGMA journal_size_limit = {CONTROL_JOURNAL_SIZE_LIMIT_BYTES}")
        log_connection_pragmas_once(connection, "control")
    except BaseException:
        connection.close()
        raise
    return connection


@contextmanager
def _connected(database_path: Path) -> Iterator[sqlite3.Connection]:
    """``_connect`` for one ``with`` block: commit or roll back as ``with connection:`` does,
    then always close.

    ``with _connect(path) as db:`` does not close the connection, and on Python 3.11+ every
    ``sqlite3.Connection`` is in a reference cycle (its statement cache wraps it), so an
    unclosed one keeps its database descriptor (two with the WAL) until a full cyclic garbage
    collection. A long-running service that did that per pass ran out of descriptors."""
    connection = _connect(database_path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def _read_snapshot(connection: sqlite3.Connection) -> Iterator[None]:
    """Run several reads as one consistent snapshot.

    In autocommit mode every SELECT is its own read transaction, so a writer that commits
    between two reads (a worker credential renewal updates ``credentials.expires_at`` and
    inserts the matching ``worker_credential_renewals`` row) is seen half-applied: the
    credential and renewal checks then disagree and refuse a live credential as
    ``Forbidden("Unauthorized")`` although nothing was revoked. A deferred read transaction
    keeps the reads on one snapshot; a lock still surfaces as ``sqlite3.OperationalError``
    (a stall), never as an authority refusal. A caller already inside a transaction keeps
    its own snapshot unchanged.
    """
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    try:
        yield
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    if connection.in_transaction:
        connection.execute("COMMIT")


@lru_cache(maxsize=1)
def _check_sqlite_runtime(connect) -> None:
    """Cache only successful checks, bound to the active SQLite connection factory."""
    message = (
        "Unsupported SQLite runtime: built-in json_extract must be deterministic and "
        "innocuous for trusted_schema=OFF recovery. Use the pinned Tessera control-plane "
        "image or a Python build linked to compatible SQLite; Python version alone is insufficient."
    )
    connection = None
    try:
        connection = connect(":memory:")
        rows = connection.execute(
            "SELECT flags FROM pragma_function_list "
            "WHERE name='json_extract' AND builtin=1 AND narg=-1"
        ).fetchall()
        required = 0x800 | 0x200000  # SQLITE_DETERMINISTIC | SQLITE_INNOCUOUS
        if not rows or not all((row[0] & required) == required for row in rows):
            raise StoreError(message)
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("CREATE TABLE runtime_probe (metadata_json TEXT);")
        connection.execute(
            "CREATE UNIQUE INDEX runtime_probe_identity "
            "ON runtime_probe(json_extract(metadata_json,'$.identity'))"
        )
        connection.execute("SELECT count(*) FROM sqlite_schema").fetchone()
    except sqlite3.Error as error:
        raise StoreError(message) from error
    finally:
        if connection is not None:
            connection.close()


def require_sqlite_runtime() -> None:
    """Reject incompatible SQLite before any control-state write, once per process."""
    _check_sqlite_runtime(sqlite3.connect)


def _create_schema(connection: sqlite3.Connection) -> None:
    """Create every table of a fresh database, without recording a schema version.

    The helpers below commit as they go, so a first start can stop half way. The version row is
    what marks a database as current, so ``initialize_state`` writes it last, in the same
    transaction as the owner (``_record_schema_version``)."""
    connection.executescript(
        """
        CREATE TABLE schema_meta (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            schema_version INTEGER NOT NULL
        );
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE principals (
            id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL REFERENCES organizations(id),
            role TEXT NOT NULL CHECK (role IN ('human', 'agent')),
            token_hash TEXT NOT NULL UNIQUE,
            revoked_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE credentials (
            id TEXT PRIMARY KEY,
            principal_id TEXT NOT NULL UNIQUE REFERENCES principals(id),
            kind TEXT NOT NULL CHECK (kind IN ('local_owner', 'human_session', 'agent', 'worker')),
            audience TEXT NOT NULL CHECK (audience IN ('control', 'worker')),
            project_id TEXT REFERENCES projects(id),
            parent_id TEXT REFERENCES credentials(id),
            expires_at TEXT,
            revoked_at TEXT,
            created_at TEXT NOT NULL,
            created_by_principal_id TEXT REFERENCES principals(id)
        );
        CREATE INDEX credentials_by_parent ON credentials(parent_id);
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL REFERENCES organizations(id),
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX projects_by_org ON projects(org_id, created_at, id);
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id),
            title TEXT NOT NULL,
            purpose TEXT NOT NULL,
            budget_cents INTEGER NOT NULL CHECK (budget_cents >= 0),
            max_duration_seconds INTEGER NOT NULL
                CHECK (max_duration_seconds BETWEEN 1 AND 86400),
            status TEXT NOT NULL CHECK (status IN ('draft', 'approved')),
            revision INTEGER NOT NULL,
            current_plan_digest TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX tasks_by_project ON tasks(project_id, created_at, id);
        CREATE TABLE task_revisions (
            task_id TEXT NOT NULL REFERENCES tasks(id),
            revision INTEGER NOT NULL,
            title TEXT NOT NULL,
            purpose TEXT NOT NULL,
            budget_cents INTEGER NOT NULL CHECK (budget_cents >= 0),
            max_duration_seconds INTEGER NOT NULL
                CHECK (max_duration_seconds BETWEEN 1 AND 86400),
            execution_spec_json TEXT,
            plan_digest TEXT NOT NULL,
            created_at TEXT NOT NULL,
            actor_principal_id TEXT REFERENCES principals(id),
            PRIMARY KEY (task_id, revision)
        );
        CREATE INDEX task_revisions_by_task ON task_revisions(task_id, revision);
        CREATE TABLE task_approvals (
            task_id TEXT NOT NULL REFERENCES tasks(id),
            plan_revision INTEGER NOT NULL,
            plan_digest TEXT NOT NULL,
            approving_principal_id TEXT NOT NULL REFERENCES principals(id),
            approved_at TEXT NOT NULL,
            PRIMARY KEY (task_id, plan_revision)
        );
        CREATE TABLE events (
            cursor INTEGER PRIMARY KEY AUTOINCREMENT,
            org_id TEXT NOT NULL REFERENCES organizations(id),
            project_id TEXT NOT NULL REFERENCES projects(id),
            task_id TEXT REFERENCES tasks(id),
            event_type TEXT NOT NULL,
            resource_revision INTEGER NOT NULL,
            actor_principal_id TEXT NOT NULL REFERENCES principals(id),
            created_at TEXT NOT NULL,
            correlation_id TEXT,
            causation_id TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE INDEX events_by_project_cursor ON events(project_id, cursor);
        CREATE TABLE idempotency (
            principal_id TEXT NOT NULL REFERENCES principals(id),
            org_id TEXT NOT NULL REFERENCES organizations(id),
            idempotency_key TEXT NOT NULL,
            method TEXT NOT NULL,
            path TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            response_status INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (principal_id, org_id, idempotency_key, method, path)
        );
        """
    )
    # Imported only after Store itself is initialized to avoid schema helpers'
    # operation-layer imports forming a module cycle during startup.
    from .agent_authority import create_agent_authority_schema
    from .agent_provenance import create_agent_provenance_schema
    from .agent_research import create_agent_research_schema
    from .artifact_custody import create_artifact_custody_schema
    from .artifact_dispositions import create_artifact_disposition_schema
    from .artifact_manifests import create_artifact_manifest_schema
    from .artifacts import create_artifact_schema, create_artifact_upload_schema
    from .astra import create_astra_consumer_schema, create_astra_schema
    from .astra_status import create_astra_status_schema
    from .capabilities import create_capability_schema
    from .credential_leases import create_credential_access_lease_schema
    from .dataset_ingestion import create_dataset_ingestion_schema
    from .execution import create_execution_schema
    from .experiments import (
        create_admitted_attempt_evidence_schema,
        create_admitted_attempt_observation_projection_schema,
        create_admitted_attempt_resolution_schema,
        create_attempt_result_assessment_schema,
        create_experiment_admission_schema,
        create_experiment_evidence_retention_schema,
        create_experiment_schema,
    )
    from .external_agents import create_external_agent_schema
    from .external_operations import (
        create_execution_recovery_schema,
        create_experiment_operation_binding_schema,
        create_external_operation_receipt_schema,
        create_external_operation_schema,
        create_kubernetes_dispatch_schema,
    )
    from .handoffs import create_handoff_schema
    from .interaction import create_interaction_schema
    from .observability import create_observability_schema
    from .project_artifact_retention import create_project_artifact_retention_schema
    from .project_artifact_store import create_project_artifact_storage_schema
    from .recovery import create_recovery_schema
    from .remote_workflows import create_remote_workflow_schema
    from .research import create_research_schema
    from .result_acceptances import create_result_acceptance_schema
    from .result_checkpoints import create_result_checkpoint_schema
    from .skills import create_skill_schema
    from .snapshot_releases import create_release_schema
    from .snapshots import create_snapshot_schema
    from .workers import create_worker_schema

    create_research_schema(connection)
    create_external_agent_schema(connection)
    create_dataset_ingestion_schema(connection)
    create_interaction_schema(connection)
    create_snapshot_schema(connection)
    create_release_schema(connection)
    create_execution_schema(connection)
    create_artifact_schema(connection)
    create_artifact_upload_schema(connection)
    create_artifact_manifest_schema(connection)
    create_artifact_disposition_schema(connection)
    create_artifact_custody_schema(connection)
    create_recovery_schema(connection)
    create_worker_schema(connection)
    create_result_checkpoint_schema(connection)
    create_skill_schema(connection)
    create_handoff_schema(connection)
    create_external_operation_schema(connection)
    create_experiment_operation_binding_schema(connection)
    create_external_operation_receipt_schema(connection)
    create_execution_recovery_schema(connection)
    create_kubernetes_dispatch_schema(connection)
    create_result_acceptance_schema(connection)
    create_credential_access_lease_schema(connection)
    create_capability_schema(connection)
    create_project_artifact_storage_schema(connection)
    create_project_artifact_retention_schema(connection)
    create_experiment_schema(connection)
    create_experiment_evidence_retention_schema(connection)
    create_experiment_admission_schema(connection)
    from .experiment_budgets import create_experiment_budget_schema

    create_experiment_budget_schema(connection)
    create_admitted_attempt_resolution_schema(connection)
    create_admitted_attempt_observation_projection_schema(connection)
    create_admitted_attempt_evidence_schema(connection)
    create_attempt_result_assessment_schema(connection)
    create_astra_schema(connection)
    create_astra_consumer_schema(connection)
    create_astra_status_schema(connection)
    create_remote_workflow_schema(connection)
    create_observability_schema(connection)
    create_agent_authority_schema(connection)
    create_agent_provenance_schema(connection)
    create_agent_research_schema(connection)
    from .generated_outputs import create_generated_output_schema

    create_generated_output_schema(connection)
    from .ordinary_docker import create_ordinary_docker_schema

    create_ordinary_docker_schema(connection)
    from .runtime_bindings import create_runtime_binding_schema

    create_runtime_binding_schema(connection)
    from .agent_sandbox import create_agent_sandbox_schema

    create_agent_sandbox_schema(connection)
    from .artifact_lineage import create_artifact_lineage_schema
    from .external_operations import create_execution_run_receipt_schema
    from .result_acceptances import create_observed_result_acceptance_schema

    create_execution_run_receipt_schema(connection)
    create_observed_result_acceptance_schema(connection)
    create_artifact_lineage_schema(connection)
    from .gate_evidence import create_gate_evidence_schema

    create_gate_evidence_schema(connection)
    from .snapshot_chunks import create_snapshot_chunk_schema

    create_snapshot_chunk_schema(connection)
    from .data_class import create_data_class_schema

    create_data_class_schema(connection)
    from .code_approval import create_code_approval_schema

    create_code_approval_schema(connection)
    from .campaign_schema import create_campaign_schema

    create_campaign_schema(connection)
    from .campaign_preapproval import create_preapproval_schema

    create_preapproval_schema(connection)
    from .provider_trust import create_provider_trust_schema

    create_provider_trust_schema(connection)
    from .execution_frames import create_execution_frame_schema

    create_execution_frame_schema(connection)
    from .campaign_standing_schema import create_standing_schema

    create_standing_schema(connection)
    from .campaign_gate_schema import create_campaign_gate_schema

    create_campaign_gate_schema(connection)
    from .gate_evidence_ingest import create_evidence_ingest_schema

    create_evidence_ingest_schema(connection)
    from .campaign_steering_schema import create_campaign_steering_schema

    create_campaign_steering_schema(connection)
    from .campaign_holdout import create_holdout_schema

    create_holdout_schema(connection)
    from .review_jobs import create_review_jobs_schema

    create_review_jobs_schema(connection)
    from .campaign_stuck import create_stuck_schema

    create_stuck_schema(connection)
    from .license_labels import create_license_schema

    create_license_schema(connection)
    from .people import create_people_schema

    create_people_schema(connection)
    from .campaign_submissions import create_submission_schema

    create_submission_schema(connection)
    from .model_spend import create_model_spend_schema

    create_model_spend_schema(connection)
    from .smoke_credentials import create_smoke_credential_schema

    create_smoke_credential_schema(connection)
    from .approval_delegations import create_delegation_schema

    create_delegation_schema(connection)
    from .grant_model_spend import create_grant_model_spend_schema

    create_grant_model_spend_schema(connection)
    from .license_labels import create_output_license_schema
    from .research_module_state import create_research_module_state_schema

    create_output_license_schema(connection)
    create_research_module_state_schema(connection)
    from .output_lookup_indexes import create_output_lookup_indexes

    create_output_lookup_indexes(connection)
    from .campaign_receipt_revisions import create_receipt_revisions_schema
    from .route_state_lookup import create_route_latest_state_indexes

    create_route_latest_state_indexes(connection)
    create_receipt_revisions_schema(connection)
    from .agent_tool_cursor import create_agent_tool_schema

    create_agent_tool_schema(connection)
    from .salad_trueup_schema import create_salad_trueup_schema

    create_salad_trueup_schema(connection)
    from .salad_claim_lookup import create_salad_claim_nonce_indexes

    create_salad_claim_nonce_indexes(connection)

    from .storage_refs import create_platform_storage_schema

    create_platform_storage_schema(connection)
    from .schema_103 import create_schema_103_tables

    create_schema_103_tables(connection)
    from .schema_104 import create_schema_104_tables

    create_schema_104_tables(connection)
    from .schema_105 import create_schema_105_tables

    create_schema_105_tables(connection)
    from .schema_106 import create_schema_106_tables

    create_schema_106_tables(connection)
    from .schema_107 import create_schema_107_tables

    create_schema_107_tables(connection)


def _record_schema_version(connection: sqlite3.Connection) -> None:
    """Mark a fresh database as current. Only once everything else in it is written."""
    connection.execute(
        "INSERT INTO schema_meta (singleton, schema_version) VALUES (1, ?)",
        (LATEST_SCHEMA_VERSION,),
    )


def command_write_detail(
    started: float,
    locked: float | None,
    commit_started: float | None,
    committed: float | None,
    ended: float,
) -> str:
    """``wait_ms body_ms commit_ms site`` of a slow ``_mutate``: timings and a code location
    only, never SQL, the request path or data. ``-`` marks a phase that never ran (no lock was
    taken, or the command failed before its COMMIT); a COMMIT that raised ends at ``ended``.
    The three fields need not sum to ``held_ms``: ``ended`` is taken before the connection
    closes, and a failed command's ``body_ms`` includes its rollback and denial record."""

    def ms(start: float | None, end: float | None) -> str:
        return "-" if start is None or end is None else f"{max(end - start, 0) * 1000:.0f}"

    body_end = commit_started if commit_started is not None else ended
    commit_end = committed if committed is not None else ended
    return (
        f"wait_ms={ms(started, locked if locked is not None else ended)} "
        f"body_ms={ms(locked, body_end)} commit_ms={ms(commit_started, commit_end)} "
        f"site={caller_site(('store.py',))}"
    )


def _lock_wait_ran_out(error: sqlite3.Error) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED: another connection held the lock past the wait."""
    return isinstance(error, sqlite3.OperationalError) and (
        getattr(error, "sqlite_errorcode", None) in {5, 6} or "locked" in str(error)
    )


def validate_database(database_path: Path) -> None:
    # A local operator may have fenced this old home for an explicit active
    # transfer. Old binaries are blocked by absence of the moved database;
    # current binaries also refuse a mistakenly restored copy at this path.
    if (database_path.parent / ".authority-moved").exists() or (
        database_path.parent / ".authority-moved"
    ).is_symlink():
        raise ValueError("Control-plane authority was moved from this state directory.")
    if _lstat_is_symlink(database_path) or not database_path.is_file():
        raise ValueError("Control-plane database is not a regular file.")
    connection = _connect(database_path)
    try:
        row = connection.execute(
            "SELECT schema_version FROM schema_meta WHERE singleton = 1"
        ).fetchone()
    except sqlite3.Error as error:
        if _lock_wait_ran_out(error):
            raise  # a writer holds the lock: a transient stall, never a missing schema
        raise ValueError("Control-plane database has no supported schema.") from error
    finally:
        connection.close()
    if row is None:
        raise ValueError(
            "Control-plane database has no schema version: its initialization did not finish."
        )
    if row["schema_version"] < SCHEMA_VERSION:
        raise ValueError("Control-plane database requires an explicit `tessera migrate`.")
    if row["schema_version"] > SCHEMA_VERSION:
        raise ValueError("Control-plane database schema version is unsupported.")
    connection = _connect(database_path)
    try:
        recovery = connection.execute(
            "SELECT state FROM control_recovery WHERE singleton = 1"
        ).fetchone()
    except sqlite3.Error as error:
        if _lock_wait_ran_out(error):
            raise
        raise ValueError("Control-plane database has no recovery state.") from error
    finally:
        connection.close()
    if recovery is None:
        raise ValueError("Control-plane database has no recovery state.")
    marker = database_path.parent / ".restore-complete"
    if recovery["state"] == "held_restore" and (_lstat_is_symlink(marker) or not marker.is_file()):
        raise ValueError("Restored control-plane state was not completely published.")


def migrate_state(state_dir: Path) -> int:
    """Explicitly migrate an existing state database and return its schema version."""
    database_path = _database_path(state_dir)
    if (state_dir / ".authority-moved").exists() or (state_dir / ".authority-moved").is_symlink():
        raise ValueError("Control-plane authority was moved from this state directory.")
    if _lstat_is_symlink(database_path) or not database_path.is_file():
        raise ValueError("Control-plane database is not a regular file.")
    return migrate_database(database_path, _connect)


def initialize_state(state_dir: Path) -> tuple[Path, Path]:
    """Create a new private state directory and return database/header paths.

    This deliberately refuses an existing target instead of guessing whether it is
    safe to add credentials to it.
    """

    state_dir = state_dir.expanduser()
    if state_dir.exists() or _lstat_is_symlink(state_dir):
        raise ValueError("State directory already exists or is not safe to initialize.")
    parent = state_dir.parent
    if not parent.is_dir() or _lstat_is_symlink(parent):
        raise ValueError("State directory parent is not a safe directory.")
    require_sqlite_runtime()
    try:
        state_dir.mkdir(mode=0o700)
        os.chmod(state_dir, 0o700)
        database_path = _database_path(state_dir)
        connection = _connect(database_path)
        try:
            _create_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            token = secrets.token_urlsafe(32)
            principal_id = "principal_" + uuid.uuid4().hex
            credential_id = "credential_" + uuid.uuid4().hex
            connection.execute(
                "INSERT INTO organizations (id, name, created_at) VALUES (?, ?, ?)",
                (LOCAL_ORG_ID, "Local personal organization", now),
            )
            connection.execute(
                """INSERT INTO principals
                (id, org_id, role, token_hash, revoked_at, created_at)
                VALUES (?, ?, 'human', ?, NULL, ?)""",
                (principal_id, LOCAL_ORG_ID, _token_hash(token), now),
            )
            connection.execute(
                """INSERT INTO credentials
                (id, principal_id, kind, audience, project_id, parent_id, expires_at,
                 revoked_at, created_at, created_by_principal_id)
                VALUES (?, ?, 'local_owner', 'control', NULL, NULL, NULL, NULL, ?, ?)""",
                (credential_id, principal_id, now, principal_id),
            )
            _record_schema_version(connection)
            connection.execute("COMMIT")
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
        os.chmod(database_path, 0o600)
        header_path = state_dir / OWNER_HEADER_NAME
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(header_path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, f"Authorization: Bearer {token}\n".encode())
        finally:
            os.close(descriptor)
        return database_path, header_path
    except Exception:
        # Leave a failed bootstrap visible for diagnosis; never delete a path that
        # might have been populated by another process after our initial check.
        raise


def canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# Marks an idempotency row that keeps only a digest of the command's response, not the
# response itself. No full response ever carries this key.
IDEMPOTENCY_STUB_KEY = "idempotency_stub"


def idempotency_stub(response: dict[str, Any], **anchors: Any) -> dict[str, Any]:
    """A small stand-in for a command response in the idempotency table.

    It keeps the response's canonical digest and size, plus any ``anchors`` a replay needs
    to rebuild the exact response from durable state (see ``Store._mutate``'s
    ``replay_stub``). Used where storing the whole response would copy large state that is
    already kept elsewhere.
    """
    encoded = json.dumps(response, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {
        **anchors,
        IDEMPOTENCY_STUB_KEY: "digest_only",
        "digest": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        "bytes": len(encoded.encode("utf-8")),
    }


class Store:
    def __init__(self, state_dir: Path):
        self.database_path = _database_path(state_dir)
        validate_database(self.database_path)

    def authenticate(self, token: str) -> dict[str, Any]:
        return self._authenticate(token, "control")

    def check_credential_route(self, actor: dict[str, Any], method: str, path: str) -> None:
        """Refuse a route a restricted credential (a smoke approver) may not use."""
        if actor.get("kind") != "human_session":
            return
        from .smoke_credentials import check_route

        connection = _connect(self.database_path)
        try:
            check_route(connection, actor, method, path)
        finally:
            connection.close()

    def owner_access(self, actor: dict[str, Any]) -> bool:
        """Whether an authenticated control credential is an owner principal (ADR 0202).

        Owner principals are the root ``local_owner`` and a ``human_session`` that is neither an
        external-agent credential nor a smoke approver. Agent and worker credentials (with or
        without a reasoning grant or an agent-run purpose) never are. Decided from the stored
        credential alone; no request header is consulted.
        """
        if actor.get("role") != "human":
            return False
        if actor.get("kind") == "local_owner":
            return self._is_root_owner(actor)
        if actor.get("kind") != "human_session":
            return False
        from .smoke_credentials import approver_grant

        connection = _connect(self.database_path)
        try:
            external = connection.execute(
                "SELECT 1 FROM external_agent_scopes WHERE credential_id=?",
                (actor["credential_id"],),
            ).fetchone()
            return external is None and approver_grant(connection, actor) is None
        finally:
            connection.close()

    def authenticate_worker(self, token: str) -> dict[str, Any]:
        """Authenticate only a worker-audience credential for future worker routes."""
        return self._authenticate(token, "worker")

    def _authenticate(self, token: str, audience: str) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            with _read_snapshot(connection):
                row = connection.execute(
                    """SELECT p.id, p.org_id, p.role, c.id AS credential_id, c.kind,
                    c.audience, c.project_id, c.expires_at, c.revoked_at, c.parent_id
                    FROM principals p LEFT JOIN credentials c ON c.principal_id = p.id
                    WHERE p.token_hash = ? AND p.revoked_at IS NULL""",
                    (_token_hash(token),),
                ).fetchone()
                actor = self._credential_principal(connection, row, audience)
            # The campaign delegation marker may only be attached in-process by the runner.
            actor.pop(CAMPAIGN_DELEGATION_KEY, None)
            # Likewise the owner-delegation marker (ADR 0122): only the delegated-decision
            # commands attach it, never anything derived from a request.
            actor.pop(OWNER_DELEGATION_KEY, None)
            return actor
        finally:
            connection.close()

    @staticmethod
    def _credential_principal(
        connection: sqlite3.Connection, row: sqlite3.Row | None, audience: str
    ) -> dict[str, Any]:
        if row is None:
            raise Forbidden("Unauthorized")
        principal = dict(row)
        if principal["credential_id"] is None:
            raise Forbidden("Unauthorized")
        credential_id: str | None = principal["credential_id"]
        seen_credentials: set[str] = set()
        credential_count = 0
        while credential_id is not None:
            credential_count += 1
            if credential_id in seen_credentials or credential_count > 16:
                raise Forbidden("Unauthorized")
            seen_credentials.add(credential_id)
            credential = connection.execute(
                """SELECT c.id, c.principal_id, c.kind, c.audience, c.project_id,
                c.parent_id, c.expires_at, c.revoked_at, c.created_at,
                p.org_id, p.role, p.revoked_at AS principal_revoked_at
                FROM credentials c JOIN principals p ON p.id = c.principal_id WHERE c.id = ?""",
                (credential_id,),
            ).fetchone()
            if (
                credential is None
                or credential["revoked_at"] is not None
                or credential["principal_revoked_at"] is not None
            ):
                raise Forbidden("Unauthorized")
            if credential["org_id"] != principal["org_id"]:
                raise Forbidden("Unauthorized")
            if credential_count == 1 and credential["audience"] != audience:
                raise Forbidden("Unauthorized")
            Store._validate_credential_structure(connection, credential)
            try:
                created_at = _parse_utc(credential["created_at"])
            except ValueError as error:
                raise Forbidden("Unauthorized") from error
            if credential["kind"] in ("worker", "agent"):
                # Use-time total lifetime, independent of how expires_at was written:
                # a worker or (renewed, ADR 0337) agent credential never authenticates past
                # issue + seven days.
                issued_bound = created_at + MAX_WORKER_CREDENTIAL_LIFETIME
                if datetime.now(UTC) > issued_bound or (
                    credential["expires_at"] is not None
                    and _parse_utc(credential["expires_at"]) > issued_bound
                ):
                    raise Forbidden("Unauthorized")
            expires_at = credential["expires_at"]
            if expires_at is not None:
                try:
                    expiry = _parse_utc(expires_at)
                except ValueError as error:
                    raise Forbidden("Unauthorized") from error
                if credential["kind"] in ("worker", "agent"):
                    # An owner renewal (worker, or a host-bound agent: ADR 0337) moves the
                    # 24-hour window's start to the renewal and must match the expiry.
                    renewal = connection.execute(
                        """SELECT renewed_at,expires_at FROM worker_credential_renewals
                        WHERE credential_id=? ORDER BY renewed_at DESC,id DESC LIMIT 1""",
                        (credential_id,),
                    ).fetchone()
                    if renewal is not None:
                        try:
                            renewed_at = _parse_utc(renewal["renewed_at"])
                        except ValueError as error:
                            raise Forbidden("Unauthorized") from error
                        if renewal["expires_at"] != expires_at or renewed_at < created_at:
                            raise Forbidden("Unauthorized")
                        created_at = renewed_at
                lifetime = timedelta(hours=24)
                if credential["kind"] == "human_session" and credential["parent_id"] is None:
                    # An enrolled person's own root credential: up to seven days from issue
                    # or from the owner's last renewal.
                    person = connection.execute(
                        "SELECT renewed_at FROM enrolled_people WHERE principal_id=?",
                        (credential["principal_id"],),
                    ).fetchone()
                    if person is None:
                        raise Forbidden("Unauthorized")
                    lifetime = MAX_PERSON_CREDENTIAL_LIFETIME
                    if person["renewed_at"] is not None:
                        try:
                            created_at = max(created_at, _parse_utc(person["renewed_at"]))
                        except ValueError as error:
                            raise Forbidden("Unauthorized") from error
                if expiry > created_at + lifetime or expiry <= datetime.now(UTC):
                    raise Forbidden("Unauthorized")
            credential_id = credential["parent_id"]
        return principal

    @staticmethod
    def _validate_credential_structure(
        connection: sqlite3.Connection, credential: sqlite3.Row
    ) -> None:
        kind = credential["kind"]
        role = credential["role"]
        audience = credential["audience"]
        project_id = credential["project_id"]
        parent_id = credential["parent_id"]
        expires_at = credential["expires_at"]
        if kind == "local_owner":
            valid = (
                role == "human"
                and audience == "control"
                and project_id is None
                and parent_id is None
                and expires_at is None
            )
        elif kind == "human_session":
            valid = role == "human" and audience == "control"
            if parent_id is None:
                # Only an owner-enrolled person (people.py) is its own enrolment root.
                valid = (
                    valid
                    and project_id is None
                    and expires_at is not None
                    and connection.execute(
                        "SELECT 1 FROM enrolled_people WHERE principal_id=?",
                        (credential["principal_id"],),
                    ).fetchone()
                    is not None
                )
        elif kind == "agent":
            valid = (
                role == "agent"
                and audience == "control"
                and project_id is not None
                and parent_id is not None
            )
        elif kind == "worker":
            valid = (
                role == "agent"
                and audience == "worker"
                and project_id is not None
                and parent_id is not None
            )
        else:
            valid = False
        if not valid or (kind != "local_owner" and expires_at is None):
            raise Forbidden("Unauthorized")
        if project_id is not None:
            project = connection.execute(
                "SELECT 1 FROM projects WHERE id = ? AND org_id = ?",
                (project_id, credential["org_id"]),
            ).fetchone()
            if project is None:
                raise Forbidden("Unauthorized")

    def list_projects(
        self, principal: dict[str, str], offset: int, limit: int
    ) -> list[dict[str, Any]]:
        from .project_modules import with_modules

        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            if principal["project_id"] is not None:
                project = self._project(connection, principal, principal["project_id"])
                return with_modules(connection, [project][offset : offset + limit])
            rows = connection.execute(
                """SELECT id, org_id, name, created_at FROM projects
                WHERE org_id = ? ORDER BY created_at, id LIMIT ? OFFSET ?""",
                (principal["org_id"], limit, offset),
            ).fetchall()
            return with_modules(connection, [dict(row) for row in rows])
        finally:
            connection.close()

    def get_project(self, principal: dict[str, str], project_id: str) -> dict[str, Any]:
        from .project_modules import with_modules

        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            return with_modules(connection, [self._project(connection, principal, project_id)])[0]
        finally:
            connection.close()

    def list_tasks(
        self, principal: dict[str, str], project_id: str, offset: int, limit: int
    ) -> list[dict[str, Any]]:
        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            self._project(connection, principal, project_id)
            rows = connection.execute(
                """SELECT id, project_id, title, purpose, budget_cents,
                max_duration_seconds, status, revision, current_plan_digest, created_at, updated_at
                FROM tasks WHERE project_id = ? ORDER BY created_at, id LIMIT ? OFFSET ?""",
                (project_id, limit, offset),
            ).fetchall()
            return [self._task_response(row) for row in rows]
        finally:
            connection.close()

    def get_task(self, principal: dict[str, str], task_id: str) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            row = self._task(connection, principal, task_id)
            return self._task_response(row)
        finally:
            connection.close()

    def get_current_task_plan(
        self, principal: dict[str, str], task_id: str, expected_digest: str
    ) -> dict[str, Any]:
        """Return only the current, checksum-verified immutable plan revision."""
        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            task = self._task(connection, principal, task_id)
            if task["current_plan_digest"] != expected_digest:
                raise Conflict("Task plan digest is no longer current.")
            row = connection.execute(
                """SELECT revision, title, purpose, budget_cents, max_duration_seconds,
                execution_spec_json, plan_digest, created_at, actor_principal_id
                FROM task_revisions WHERE task_id = ? AND plan_digest = ?""",
                (task_id, expected_digest),
            ).fetchone()
            if row is None:
                raise Conflict("Current task plan is missing.")
            plan = self._revision_response(row)
            if (
                plan_digest(
                    plan["title"],
                    plan["purpose"],
                    plan["budget_cents"],
                    plan["max_duration_seconds"],
                    plan["execution_spec"],
                )
                != expected_digest
            ):
                raise Conflict("Current task plan checksum is invalid.")
            return {"task_id": task_id, "project_id": task["project_id"], **plan}
        finally:
            connection.close()

    def list_task_revisions(
        self, principal: dict[str, str], task_id: str, offset: int, limit: int
    ) -> list[dict[str, Any]]:
        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            self._task(connection, principal, task_id)
            rows = connection.execute(
                """SELECT revision, title, purpose, budget_cents, max_duration_seconds,
                execution_spec_json, plan_digest, created_at, actor_principal_id
                FROM task_revisions WHERE task_id = ? ORDER BY revision LIMIT ? OFFSET ?""",
                (task_id, limit, offset),
            ).fetchall()
            return [self._revision_response(row) for row in rows]
        finally:
            connection.close()

    def labbook(
        self, principal: dict[str, str], project_id: str, after: int, limit: int
    ) -> list[dict[str, Any]]:
        connection = _connect(self.database_path)
        try:
            principal = self._live_principal(connection, principal)
            self._project(connection, principal, project_id)
            hidden, reader = self._hidden_events(principal)
            rows = connection.execute(
                f"""SELECT cursor, project_id, task_id, event_type, resource_revision,
                actor_principal_id, created_at, correlation_id, causation_id,
                payload_json FROM events
                WHERE project_id = ? AND cursor > ? AND NOT {hidden} ORDER BY cursor LIMIT ?""",
                (project_id, after, *reader, limit),
            ).fetchall()
            return [
                {
                    "cursor": row["cursor"],
                    "project_id": row["project_id"],
                    "task_id": row["task_id"],
                    "event_type": row["event_type"],
                    "resource_revision": row["resource_revision"],
                    "actor_principal_id": row["actor_principal_id"],
                    "created_at": row["created_at"],
                    "correlation_id": row["correlation_id"],
                    "causation_id": row["causation_id"],
                    "payload": json.loads(row["payload_json"]),
                }
                for row in rows
            ]
        finally:
            connection.close()

    def me(self, principal: dict[str, Any]) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            actor = self._live_principal(connection, principal)
            return self._credential_response(actor)
        finally:
            connection.close()

    def recovery_status(self, principal: dict[str, Any]) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            actor = self._live_principal(connection, principal)
            row = connection.execute("SELECT * FROM control_recovery WHERE singleton=1").fetchone()
            grant_scope = ""
            parameters: list[Any] = [actor["org_id"]]
            if actor["project_id"] is not None:
                grant_scope = " AND project_id=?"
                parameters.append(actor["project_id"])
            count = connection.execute(
                (
                    """SELECT COUNT(*) FROM execution_grants
                    WHERE status IN ('active', 'cancel_requested')
                    AND project_id IN (SELECT id FROM projects WHERE org_id=?)"""
                    + grant_scope
                ),
                parameters,
            ).fetchone()[0]
            grants = connection.execute(
                """SELECT id, project_id, task_id, status, revision, epoch, expires_at,
                currency, max_exposure_cents
                FROM execution_grants WHERE status IN ('active', 'cancel_requested')
                AND project_id IN (SELECT id FROM projects WHERE org_id=?)
                """
                + grant_scope
                + " ORDER BY created_at, id LIMIT 100",
                parameters,
            ).fetchall()
            return {
                "state": row["state"],
                "recovery_hold": row["state"] == "held_restore",
                "incarnation_id": row["incarnation"],
                "restore_id": row["restore_id"],
                "source_backup": {
                    "digest": row["source_backup_digest"],
                    "event_watermark": row["event_watermark"],
                    "restored_at": row["restored_at"],
                },
                "original_branch_fenced": False,
                "unknown_post_backup_activity": row["state"] == "held_restore",
                "promotion": {
                    "supported": False,
                    "mode": "manual_fenced_rebuild_only",
                    "original_writer_fence_required": True,
                    "external_operation_reconciliation_required": True,
                    "fresh_enrollment_required": True,
                    "fresh_human_authorization_required": True,
                },
                "unresolved_grants": {
                    "count": count,
                    "listed_count": len(grants),
                    "truncated": count > len(grants),
                    "grants": [dict(grant) for grant in grants],
                },
            }
        finally:
            connection.close()

    def list_credentials(
        self, principal: dict[str, Any], offset: int, limit: int
    ) -> list[dict[str, Any]]:
        connection = _connect(self.database_path)
        try:
            actor = self._live_principal(connection, principal)
            if not self._is_root_owner(actor):
                raise Forbidden("Only a local owner can list credentials.")
            rows = connection.execute(
                """SELECT c.id AS credential_id, p.id, p.org_id, p.role, c.kind, c.audience,
                c.project_id, c.expires_at, c.revoked_at, c.parent_id
                FROM credentials c JOIN principals p ON p.id = c.principal_id
                WHERE p.org_id = ? ORDER BY c.created_at, c.id LIMIT ? OFFSET ?""",
                (actor["org_id"], limit, offset),
            ).fetchall()
            return [self._credential_response(dict(row)) for row in rows]
        finally:
            connection.close()

    def issue_credential(
        self,
        principal: dict[str, Any],
        key: str,
        digest: str,
        payload: dict[str, Any],
        token: str,
    ) -> tuple[int, dict[str, Any]]:
        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            if not self._is_root_owner(actor):
                raise Forbidden("Only a local owner can issue credentials.")
            expires_at = _parse_utc(payload["expires_at"])
            now_datetime = datetime.now(UTC)
            if expires_at <= now_datetime or expires_at > now_datetime + timedelta(hours=24):
                raise Conflict("Credential expiry must be within the next 24 hours.")
            project_id = payload.get("project_id")
            if project_id is not None:
                self._project(connection, actor, project_id)
            credential_id = "credential_" + uuid.uuid4().hex
            principal_id = "principal_" + uuid.uuid4().hex
            role = "human" if payload["kind"] == "human_session" else "agent"
            now = utc_now()
            connection.execute(
                """INSERT INTO principals
                (id, org_id, role, token_hash, revoked_at, created_at)
                VALUES (?, ?, ?, ?, NULL, ?)""",
                (principal_id, actor["org_id"], role, _token_hash(token), now),
            )
            connection.execute(
                """INSERT INTO credentials
                (id, principal_id, kind, audience, project_id, parent_id, expires_at,
                 revoked_at, created_at, created_by_principal_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                (
                    credential_id,
                    principal_id,
                    payload["kind"],
                    payload["audience"],
                    project_id,
                    actor["credential_id"],
                    _utc_string(expires_at),
                    now,
                    actor["id"],
                ),
            )
            if payload.get("external_agent") is not None:
                from .models import ExternalAgentScope

                if payload["kind"] != "agent":
                    raise Forbidden("External scopes require an agent credential.")
                scope = ExternalAgentScope.model_validate(payload["external_agent"])
                connection.execute(
                    "INSERT INTO external_agent_scopes VALUES (?, ?, ?)",
                    (credential_id, json.dumps(scope.actions), scope.destination),
                )
                from .external_agents import enforce_seat_rules

                # Inside the transaction: a refusal leaves no principal, credential or scope.
                enforce_seat_rules(connection, credential_id)
            self._audit(
                connection,
                actor,
                "credential.created",
                "allowed",
                {
                    "credential_id": credential_id,
                    "kind": payload["kind"],
                    "audience": payload["audience"],
                    "project_id": project_id,
                    "expires_at": _utc_string(expires_at),
                },
                project_id=project_id,
            )
            return 201, self._credential_response(
                {
                    "credential_id": credential_id,
                    "id": principal_id,
                    "org_id": actor["org_id"],
                    "role": role,
                    "kind": payload["kind"],
                    "audience": payload["audience"],
                    "project_id": project_id,
                    "expires_at": _utc_string(expires_at),
                    "revoked_at": None,
                    "parent_id": actor["credential_id"],
                }
            )

        return self._mutate(principal, key, "POST", "/credentials", digest, command)

    def revoke_credential(
        self, principal: dict[str, Any], credential_id: str, key: str, digest: str
    ) -> tuple[int, dict[str, Any]]:
        path = f"/credentials/{credential_id}/revoke"

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            row = connection.execute(
                """SELECT c.id AS credential_id, p.id, p.org_id, p.role, c.kind, c.audience,
                c.project_id, c.expires_at, c.revoked_at, c.parent_id
                FROM credentials c JOIN principals p ON p.id = c.principal_id
                WHERE c.id = ? AND p.org_id = ?""",
                (credential_id, actor["org_id"]),
            ).fetchone()
            if row is None:
                raise NotFound("Credential was not found.")
            credential = dict(row)
            if not self._is_root_owner(actor) and credential["id"] != actor["id"]:
                raise Forbidden("Only a local owner can revoke other credentials.")
            if credential["revoked_at"] is None:
                revoked_at = utc_now()
                connection.execute(
                    "UPDATE credentials SET revoked_at = ? WHERE id = ?",
                    (revoked_at, credential_id),
                )
                credential["revoked_at"] = revoked_at
                self._audit(
                    connection,
                    actor,
                    "credential.revoked",
                    "allowed",
                    {"credential_id": credential_id, "kind": credential["kind"]},
                    project_id=credential["project_id"],
                )
            return 200, self._credential_response(credential)

        return self._mutate(principal, key, "POST", path, digest, command)

    def renew_worker_credential(
        self,
        principal: dict[str, Any],
        credential_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Human renewal retains the principal, token and operation-journal identity.

        A worker credential, or (ADR 0337) an agent credential whose principal is the bound
        host of a live agent's name in the credential's project at renewal time."""

        def eligible(connection, actor):
            if not self._is_root_owner(actor):
                raise Forbidden("Only a local owner can renew worker credentials.")
            row = connection.execute(
                """SELECT p.id,p.org_id,c.kind FROM credentials c
                JOIN principals p ON p.id=c.principal_id
                WHERE c.id=? AND p.org_id=? AND c.kind IN ('worker','agent')""",
                (credential_id, actor["org_id"]),
            ).fetchone()
            if row is None:
                raise NotFound("Worker credential was not found.")
            # Expired/revoked credentials are never revived by renewal.
            if row["kind"] == "worker":
                return self._live_principal(connection, dict(row), audience="worker")
            agent = self._live_principal(connection, dict(row), external_allowed=True)
            if agent["credential_id"] != credential_id or not _bound_agent_host(connection, agent):
                raise Forbidden(
                    "Only an agent credential bound as a live agent's host can be renewed "
                    "(tessera agent host AGENT --principal-id ID)."
                )
            return agent

        def command(connection, actor):
            worker = eligible(connection, actor)
            expiry, now = _parse_utc(payload["expires_at"]), datetime.now(UTC)
            if expiry <= now or expiry > now + timedelta(hours=24):
                raise Conflict("Credential expiry must be within the next 24 hours.")
            if expiry <= _parse_utc(worker["expires_at"]):
                raise Conflict("Renewal must extend current expiry.")
            parent = connection.execute(
                "SELECT expires_at FROM credentials WHERE id=?", (worker["parent_id"],)
            ).fetchone()
            if parent["expires_at"] is not None and expiry > _parse_utc(parent["expires_at"]):
                raise Forbidden("Renewal cannot outlive its parent credential.")
            # Total lifetime is fail-closed at control, whoever renews: a worker token
            # never lives past issue + MAX_WORKER_CREDENTIAL_LIFETIME; then re-enroll.
            issued = connection.execute(
                "SELECT created_at FROM credentials WHERE id=?", (credential_id,)
            ).fetchone()
            if expiry > _parse_utc(issued["created_at"]) + MAX_WORKER_CREDENTIAL_LIFETIME:
                if worker["kind"] == "agent":
                    raise Conflict(
                        "Agent host credential renewal cannot pass seven days after issue; "
                        "enroll a new agent credential."
                    )
                raise Conflict(
                    "Worker credential renewal cannot pass seven days after issue; "
                    "enroll a new worker credential."
                )
            connection.execute(
                "UPDATE credentials SET expires_at=? WHERE id=?",
                (_utc_string(expiry), credential_id),
            )
            connection.execute(
                "INSERT INTO worker_credential_renewals VALUES (?,?,?,?,?)",
                (
                    "renewal_" + uuid.uuid4().hex,
                    credential_id,
                    _utc_string(now),
                    _utc_string(expiry),
                    actor["id"],
                ),
            )
            self._audit(
                connection,
                actor,
                "credential.renewed",
                "allowed",
                {
                    "credential_id": credential_id,
                    "expires_at": _utc_string(expiry),
                    **({"kind": "agent"} if worker["kind"] == "agent" else {}),
                },
                project_id=worker["project_id"],
            )
            worker["expires_at"] = _utc_string(expiry)
            return 200, self._credential_response(worker)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/credentials/{credential_id}/renew",
            digest,
            command,
            replay_guard=lambda c, a, _: eligible(c, a),
        )

    def create_project(
        self, principal: dict[str, str], key: str, digest: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """``payload``: the name, and optionally the ``modules`` to activate and the project's
        ``involvement_level``. All of it is written in one transaction, or none of it."""
        from .project_modules import find_installed

        installed = find_installed(payload.get("modules") or ())
        return self._mutate(
            principal,
            key,
            "POST",
            "/projects",
            digest,
            lambda c, a: self._create_project_transaction(c, a, payload, installed),
        )

    def _create_project_transaction(self, connection, actor, payload, installed=None):
        def command(
            connection: sqlite3.Connection, actor: dict[str, str]
        ) -> tuple[int, dict[str, Any]]:
            if actor["project_id"] is not None:
                raise Forbidden("Project-scoped credentials cannot create projects.")
            now = utc_now()
            project = {
                "id": "project_" + uuid.uuid4().hex,
                "org_id": actor["org_id"],
                "name": payload["name"],
                "created_at": now,
            }
            connection.execute(
                "INSERT INTO projects (id, org_id, name, created_at) VALUES (?, ?, ?, ?)",
                (project["id"], project["org_id"], project["name"], now),
            )
            self._event(
                connection,
                actor,
                project["id"],
                None,
                "project.created",
                1,
                {"name": project["name"]},
            )
            from .involvement import set_project_involvement
            from .project_modules import activate, with_modules

            for module_id in payload.get("modules") or ():
                activate(connection, actor, project["id"], module_id, (installed or {})[module_id])
            level = payload.get("involvement_level")
            if level is not None:
                set_project_involvement(
                    connection, actor, project["id"], level, "Set when the project was created."
                )
            return 201, with_modules(connection, [project])[0]

        return command(connection, actor)

    def create_task(
        self,
        principal: dict[str, str],
        project_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        path = f"/projects/{project_id}/tasks"

        def command(
            connection: sqlite3.Connection, actor: dict[str, str]
        ) -> tuple[int, dict[str, Any]]:
            self._project(connection, actor, project_id)
            now = utc_now()
            current_plan_digest = plan_digest(
                payload["title"],
                payload["purpose"],
                payload["budget_cents"],
                payload["max_duration_seconds"],
                None,
            )
            task = {
                "id": "task_" + uuid.uuid4().hex,
                "project_id": project_id,
                "title": payload["title"],
                "purpose": payload["purpose"],
                "budget_cents": payload["budget_cents"],
                "max_duration_seconds": payload["max_duration_seconds"],
                "status": "draft",
                "revision": 1,
                "current_plan_digest": current_plan_digest,
                "created_at": now,
                "updated_at": now,
                "execution_granted": False,
            }
            connection.execute(
                """INSERT INTO tasks (id, project_id, title, purpose, budget_cents,
                max_duration_seconds, status, revision, current_plan_digest, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task["id"],
                    task["project_id"],
                    task["title"],
                    task["purpose"],
                    task["budget_cents"],
                    task["max_duration_seconds"],
                    task["status"],
                    task["revision"],
                    task["current_plan_digest"],
                    now,
                    now,
                ),
            )
            connection.execute(
                """INSERT INTO task_revisions
                (task_id, revision, title, purpose, budget_cents, max_duration_seconds,
                 execution_spec_json, plan_digest, created_at, actor_principal_id)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)""",
                (
                    task["id"],
                    task["revision"],
                    task["title"],
                    task["purpose"],
                    task["budget_cents"],
                    task["max_duration_seconds"],
                    task["current_plan_digest"],
                    now,
                    actor["id"],
                ),
            )
            self._event(
                connection,
                actor,
                project_id,
                task["id"],
                "task.created",
                1,
                {
                    "plan_digest": task["current_plan_digest"],
                    "status": "draft",
                    "title": task["title"],
                },
            )
            return 201, self._task_response(task)

        return self._mutate(principal, key, "POST", path, digest, command)

    def approve_task(
        self,
        principal: dict[str, str],
        task_id: str,
        key: str,
        digest: str,
        expected_revision: int,
        expected_plan_digest: str | None,
    ) -> tuple[int, dict[str, Any]]:
        path = f"/tasks/{task_id}/approve"

        def command(
            connection: sqlite3.Connection, actor: dict[str, str]
        ) -> tuple[int, dict[str, Any]]:
            task = self._task(connection, actor, task_id)
            if actor["role"] != "human":
                raise Forbidden("Human approval is required.")
            require_decision_actor(actor, forbidden=Forbidden)
            if task["revision"] != expected_revision or task["status"] != "draft":
                raise Conflict("Task revision is no longer approvable.")
            if (
                expected_plan_digest is not None
                and task["current_plan_digest"] != expected_plan_digest
            ):
                raise Conflict("Task plan digest is no longer approvable.")
            now = utc_now()
            connection.execute(
                """UPDATE tasks SET status = 'approved', revision = revision + 1, updated_at = ?
                WHERE id = ? AND revision = ? AND status = 'draft'""",
                (now, task_id, expected_revision),
            )
            updated = dict(task)
            updated.update(status="approved", revision=expected_revision + 1, updated_at=now)
            connection.execute(
                """INSERT INTO task_approvals
                (task_id, plan_revision, plan_digest, approving_principal_id, approved_at)
                VALUES (?, ?, ?, ?, ?)""",
                (task_id, expected_revision, task["current_plan_digest"], actor["id"], now),
            )
            self._event(
                connection,
                actor,
                task["project_id"],
                task_id,
                "task.approved",
                expected_revision + 1,
                {
                    "approved_plan_digest": task["current_plan_digest"],
                    "approved_plan_revision": expected_revision,
                    "approving_principal_id": actor["id"],
                    "status": "approved",
                    "approval_scope": "research_plan_only",
                    "execution_granted": False,
                },
            )
            return 200, self._task_response(updated)

        return self._mutate(principal, key, "POST", path, digest, command)

    def revise_task_plan(
        self,
        principal: dict[str, str],
        task_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        path = f"/tasks/{task_id}/plan"

        def command(
            connection: sqlite3.Connection, actor: dict[str, str]
        ) -> tuple[int, dict[str, Any]]:
            task = self._task(connection, actor, task_id)
            if actor["role"] != "human":
                raise Forbidden("Human plan revision is required.")
            if task["revision"] != payload["expected_revision"]:
                raise Conflict("Task revision is no longer current.")
            if connection.execute(
                """SELECT 1 FROM execution_grants
                WHERE task_id = ? AND status != 'reconciled' LIMIT 1""",
                (task_id,),
            ).fetchone():
                raise Conflict(
                    "Reconcile outstanding execution authority before revising the plan."
                )
            now = utc_now()
            revision = task["revision"] + 1
            execution_spec = payload["execution_spec"]
            current_plan_digest = plan_digest(
                payload["title"],
                payload["purpose"],
                payload["budget_cents"],
                payload["max_duration_seconds"],
                execution_spec,
            )
            connection.execute(
                """UPDATE tasks SET title = ?, purpose = ?, budget_cents = ?,
                max_duration_seconds = ?, status = 'draft', revision = ?, current_plan_digest = ?,
                updated_at = ? WHERE id = ? AND revision = ?""",
                (
                    payload["title"],
                    payload["purpose"],
                    payload["budget_cents"],
                    payload["max_duration_seconds"],
                    revision,
                    current_plan_digest,
                    now,
                    task_id,
                    task["revision"],
                ),
            )
            connection.execute(
                """INSERT INTO task_revisions
                (task_id, revision, title, purpose, budget_cents, max_duration_seconds,
                 execution_spec_json, plan_digest, created_at, actor_principal_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    revision,
                    payload["title"],
                    payload["purpose"],
                    payload["budget_cents"],
                    payload["max_duration_seconds"],
                    json.dumps(execution_spec, separators=(",", ":"), sort_keys=True),
                    current_plan_digest,
                    now,
                    actor["id"],
                ),
            )
            updated = dict(task)
            updated.update(
                title=payload["title"],
                purpose=payload["purpose"],
                budget_cents=payload["budget_cents"],
                max_duration_seconds=payload["max_duration_seconds"],
                status="draft",
                revision=revision,
                current_plan_digest=current_plan_digest,
                updated_at=now,
            )
            self._event(
                connection,
                actor,
                task["project_id"],
                task_id,
                "task.plan_revised",
                revision,
                {
                    "invalidated_approval": task["status"] == "approved",
                    "plan_digest": current_plan_digest,
                    "status": "draft",
                },
            )
            return 200, self._task_response(updated)

        return self._mutate(principal, key, "PUT", path, digest, command)

    def _mutate(
        self,
        principal: dict[str, str],
        key: str,
        method: str,
        path: str,
        digest: str,
        command: Any,
        *,
        audience: str = "control",
        replay_guard: Any | None = None,
        stub_response: Any | None = None,
        replay_stub: Any | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Run ``command`` once per idempotency key, in one write transaction.

        By default the full response is stored and a same-key, same-request retry returns
        it. ``stub_response(status, response)`` stores a small digest stub (see
        ``idempotency_stub``) in the same row and transaction instead. A retry of a stubbed
        row is answered only through ``replay_stub(connection, principal, stub)``, which must
        rebuild a response whose canonical digest equals the stub's; without
        ``replay_stub``, or on a digest mismatch, the retry is refused with Conflict.
        """
        connection = _connect(self.database_path)
        live_principal: dict[str, Any] | None = None
        lineage_token = None
        recovery_state: str | None = None
        write_started = time.monotonic()
        write_locked: float | None = None
        commit_started: float | None = None
        committed: float | None = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            write_locked = time.monotonic()
            live_principal = self._live_principal(connection, principal, audience=audience)
            if live_principal.get("kind") == "human_session":
                from .smoke_credentials import check_route

                # A smoke grant's approver credential can only approve (and read).
                check_route(connection, live_principal, method, path)
            recovery = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
            recovery_state = recovery["state"] if recovery is not None else None
            if recovery is None or recovery["state"] != "active":
                raise Forbidden("Control state is held after restore; mutations are disabled.")
            marker = principal.get(CAMPAIGN_DELEGATION_KEY)
            intent = None
            if marker is not None:
                from .campaign_delegation import admit

                intent = admit(connection, live_principal, marker, method, path, digest, key)
            existing = connection.execute(
                """SELECT request_digest, response_status, response_json FROM idempotency
                WHERE principal_id = ? AND org_id = ? AND idempotency_key = ?
                AND method = ? AND path = ?""",
                (live_principal["id"], live_principal["org_id"], key, method, path),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != digest:
                    raise Conflict("Idempotency key was already used with a different request.")
                response = json.loads(existing["response_json"])
                if (
                    stub_response is not None
                    and isinstance(response, dict)
                    and IDEMPOTENCY_STUB_KEY in response
                ):
                    if replay_stub is None:
                        raise Conflict("This command keeps no replayable response; read state.")
                    stub = response
                    response = replay_stub(connection, live_principal, stub)
                    if canonical_digest(response) != stub["digest"]:
                        raise Conflict("Replayed response no longer matches its recorded digest.")
                if replay_guard is not None:
                    replay_guard(connection, live_principal, response)
                connection.execute("COMMIT")
                return existing["response_status"], response
            command_id = "command_" + uuid.uuid4().hex
            lineage_token = _EVENT_LINEAGE.set((command_id, command_id))
            status, response = command(connection, live_principal)
            if intent is not None:
                from .campaign_delegation import complete

                complete(connection, intent, status, response)
            connection.execute(
                """INSERT INTO idempotency
                (principal_id, org_id, idempotency_key, method, path, request_digest,
                 response_status, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    live_principal["id"],
                    live_principal["org_id"],
                    key,
                    method,
                    path,
                    digest,
                    status,
                    json.dumps(
                        response if stub_response is None else stub_response(status, response),
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    utc_now(),
                ),
            )
            commit_started = time.monotonic()
            connection.execute("COMMIT")
            committed = time.monotonic()
            return status, response
        except Exception as error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            # A refusal stays a refusal: the denial record is best effort, so a lock stall
            # (or any failure) while writing it can never replace the original error.
            try:
                if isinstance(error, Forbidden) and live_principal is not None:
                    self._record_denial(
                        live_principal,
                        method,
                        path,
                        held_recovery=recovery_state == "held_restore",
                    )
                elif (
                    isinstance(error, Conflict)
                    and live_principal is not None
                    and live_principal.get("kind") == "agent"
                ):
                    self._record_denial(live_principal, method, path, outcome="failed")
            except Exception:  # noqa: BLE001 - never mask the refusal being re-raised
                _LOG.warning("Denial record failed; the refusal is still raised.", exc_info=True)
            raise
        finally:
            ended = time.monotonic()
            if lineage_token is not None:
                _EVENT_LINEAGE.reset(lineage_token)
            connection.close()

            # Where a slow write spent its time: the wait for the lock, the command body, the
            # COMMIT, and the code site that issued it (never the path, which names resources).
            def timings() -> str:
                return command_write_detail(
                    write_started, write_locked, commit_started, committed, ended
                )

            log_if_slow("command_write", write_started, detail=timings)
            # Waiting for and holding the write lock both age leases and heartbeats (item 2).
            control_stall.note_monotonic(write_started)
            # ``command_write`` includes the wait for the lock; this one starts once the write
            # owns it, so a slow line names a holder rather than a waiter (ADR 0258).
            if write_locked is not None:
                log_if_slow("command_write_held", write_locked, detail=timings)

    @staticmethod
    def _project(
        connection: sqlite3.Connection, principal: dict[str, Any], project_id: str
    ) -> dict[str, Any]:
        if principal["project_id"] is not None and principal["project_id"] != project_id:
            raise NotFound("Project was not found.")
        row = connection.execute(
            "SELECT id, org_id, name, created_at FROM projects WHERE id = ? AND org_id = ?",
            (project_id, principal["org_id"]),
        ).fetchone()
        if row is None:
            raise NotFound("Project was not found.")
        return dict(row)

    @staticmethod
    def _live_principal(
        connection: sqlite3.Connection,
        principal: dict[str, Any],
        *,
        audience: str = "control",
        external_allowed: bool = False,
    ) -> dict[str, Any]:
        # One snapshot: a concurrent renewal must not be read half-applied (_read_snapshot).
        with _read_snapshot(connection):
            row = connection.execute(
                """SELECT p.id, p.org_id, p.role, c.id AS credential_id, c.kind,
                c.audience, c.project_id, c.expires_at, c.revoked_at, c.parent_id
                FROM principals p LEFT JOIN credentials c ON c.principal_id = p.id
                WHERE p.id = ? AND p.org_id = ? AND p.revoked_at IS NULL""",
                (principal["id"], principal["org_id"]),
            ).fetchone()
            actor = Store._credential_principal(connection, row, audience)
            external = (
                not external_allowed
                and connection.execute(
                    "SELECT 1 FROM external_agent_scopes WHERE credential_id=?",
                    (actor["credential_id"],),
                ).fetchone()
            )
        # The automation labels belong to owner principals only (ADR 0202): the API refuses them
        # from any other credential, and they are never carried onto a non-human actor.
        if actor["role"] == "human":
            if principal.get(AUTOMATION_KEY):
                actor[AUTOMATION_KEY] = principal[AUTOMATION_KEY]
            if principal.get(DELEGATION_KEY):
                actor[DELEGATION_KEY] = principal[DELEGATION_KEY]
        if external:
            raise Forbidden("External agents must use scoped external-agent endpoints.")
        return actor

    @staticmethod
    def _is_root_owner(principal: dict[str, Any]) -> bool:
        return (
            principal["role"] == "human"
            and principal["kind"] == "local_owner"
            and principal["parent_id"] is None
        )

    @classmethod
    def _hidden_events(cls, principal: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
        """An SQL condition on ``events`` for what this reader may not see, and its parameters.

        The root owner sees every event. The MCP events of a project tell of everyone's calls,
        grants and approvals, so another reader sees only the grants they gave and the approvals
        that are theirs to decide, as in the hub's listings. Any other ``mcp.`` event is hidden,
        a new kind included. The ``owner_decision.`` events of a request about an MCP call follow
        ``_hidden_requests``. Put it in the query, so that a page is filled with visible events.
        """
        if cls._is_root_owner(principal):
            return "(0)", ()
        return f"({_HIDDEN_MCP_EVENT} OR {_HIDDEN_REQUEST_EVENT})", (principal["id"],) * 3

    @classmethod
    def _hidden_requests(cls, principal: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
        """An SQL condition on ``owner_decision_requests r`` for what this person may not see, and
        its parameters. A request about an MCP call names the tool, the arguments' digest and the
        decision, so only the root owner and the person who must approve the call see it."""
        if cls._is_root_owner(principal):
            return "(0)", ()
        return _HIDDEN_MCP_REQUEST, (principal["id"],)

    @staticmethod
    def _credential_response(principal: dict[str, Any]) -> dict[str, Any]:
        return {
            "credential_id": principal["credential_id"],
            "principal_id": principal["id"],
            "org_id": principal["org_id"],
            "role": principal["role"],
            "kind": principal["kind"],
            "audience": principal["audience"],
            "project_id": principal["project_id"],
            "expires_at": principal["expires_at"],
            "revoked_at": principal["revoked_at"],
            "parent_id": principal["parent_id"],
        }

    @staticmethod
    def _task(
        connection: sqlite3.Connection, principal: dict[str, Any], task_id: str
    ) -> dict[str, Any]:
        row = connection.execute(
            """SELECT t.id, t.project_id, t.title, t.purpose, t.budget_cents,
            t.max_duration_seconds, t.status, t.revision, t.current_plan_digest,
            t.created_at, t.updated_at
            FROM tasks t JOIN projects p ON p.id = t.project_id
            WHERE t.id = ? AND p.org_id = ?""",
            (task_id, principal["org_id"]),
        ).fetchone()
        if row is None:
            raise NotFound("Task was not found.")
        task = dict(row)
        if principal["project_id"] is not None and principal["project_id"] != task["project_id"]:
            raise NotFound("Task was not found.")
        return task

    @staticmethod
    def _task_response(task: dict[str, Any] | sqlite3.Row) -> dict[str, Any]:
        result = dict(task)
        result["plan_digest"] = result["current_plan_digest"]
        result["execution_granted"] = False
        return result

    @staticmethod
    def _revision_response(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "revision": row["revision"],
            "title": row["title"],
            "purpose": row["purpose"],
            "budget_cents": row["budget_cents"],
            "max_duration_seconds": row["max_duration_seconds"],
            "execution_spec": (
                json.loads(row["execution_spec_json"])
                if row["execution_spec_json"] is not None
                else None
            ),
            "plan_digest": row["plan_digest"],
            "created_at": row["created_at"],
            "actor_principal_id": row["actor_principal_id"],
        }

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        principal: dict[str, str],
        project_id: str,
        task_id: str | None,
        event_type: str,
        revision: int,
        payload: dict[str, Any],
    ) -> None:
        lineage = _EVENT_LINEAGE.get()
        if event_type in DECISION_EVENT_TYPES and "kind" in principal:
            payload = {**payload, **decision_provenance(principal)}
        connection.execute(
            """INSERT INTO events
            (org_id, project_id, task_id, event_type, resource_revision,
              actor_principal_id, created_at, correlation_id, causation_id, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                principal["org_id"],
                project_id,
                task_id,
                event_type,
                revision,
                principal["id"],
                utc_now(),
                lineage[0] if lineage is not None else None,
                lineage[1] if lineage is not None else None,
                json.dumps(payload, separators=(",", ":"), sort_keys=True),
            ),
        )

    @staticmethod
    def _audit(
        connection: sqlite3.Connection,
        principal: dict[str, Any],
        event_type: str,
        decision: str,
        payload: dict[str, Any],
        *,
        project_id: str | None = None,
    ) -> None:
        """Write a deliberately minimal audit record within its command transaction."""
        lineage = _EVENT_LINEAGE.get()
        connection.execute(
            """INSERT INTO operator_audit_events
            (org_id,project_id,event_type,decision,actor_principal_id,correlation_id,
             causation_id,created_at,payload_json)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                principal["org_id"],
                project_id,
                event_type,
                decision,
                principal["id"],
                lineage[0] if lineage is not None else None,
                lineage[1] if lineage is not None else None,
                utc_now(),
                json.dumps(payload, separators=(",", ":"), sort_keys=True),
            ),
        )

    def record_route_denial(self, actor: dict[str, Any], method: str, route: str) -> None:
        """Record a write the route access layer refused to an authenticated credential.

        Best effort, like the record of a refused command: a failure is logged and never
        replaces the refusal. A lock held past ``ROUTE_DENIAL_LOCK_WAIT_SECONDS`` is such a
        failure, for the control database and for the held sink. Any recovery state but
        ``active`` counts as held, so a restored history is never written to."""
        try:
            with bounded_lock_wait(ROUTE_DENIAL_LOCK_WAIT_SECONDS):
                connection = _connect(self.database_path)
                try:
                    recovery = connection.execute(
                        "SELECT state FROM control_recovery WHERE singleton=1"
                    ).fetchone()
                finally:
                    connection.close()
                held = recovery is None or recovery["state"] != "active"
                self._record_denial(actor, method, route, held_recovery=held)
        except Exception:  # noqa: BLE001 - never mask the refusal
            _LOG.warning("Denial record failed; the refusal is still raised.", exc_info=True)

    def _record_denial(
        self,
        principal: dict[str, Any],
        method: str,
        path: str,
        *,
        held_recovery: bool = False,
        outcome: str = "denied",
    ) -> None:
        """Persist an authenticated privileged denial after its failed transaction rolls back."""
        if held_recovery:
            # A held restore is permanently immutable. Its denial audit remains
            # durable, but is operational metadata outside the restored history.
            from .observability import record_held_denial

            record_held_denial(self.database_path.parent, principal, method, path)
            return
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            command_id = "command_" + uuid.uuid4().hex
            token = _EVENT_LINEAGE.set((command_id, command_id))
            try:
                self._audit(
                    connection,
                    principal,
                    "privileged.command_" + outcome,
                    "denied",
                    {"method": method, "path": path},
                    project_id=principal.get("project_id"),
                )
                if principal.get("kind") == "agent" and principal.get("project_id"):
                    from .agent_provenance import record_agent_provenance

                    record_agent_provenance(
                        connection,
                        principal,
                        principal["project_id"],
                        {
                            "record_id": command_id + "_" + outcome,
                            "kind": "permission",
                            "outcome": outcome,
                            "correlation_id": command_id,
                            "error_code": "permission_denied"
                            if outcome == "denied"
                            else "invalid_request",
                            "references": {},
                        },
                    )
                connection.execute("COMMIT")
            finally:
                _EVENT_LINEAGE.reset(token)
        except (sqlite3.Error, StoreError):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            # An audit-storage outage must not turn a denial into an allow.
            _LOG.warning("Privileged command denial could not be durably recorded.", exc_info=True)
        finally:
            connection.close()
