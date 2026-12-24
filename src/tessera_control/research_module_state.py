"""Per-instance research-module state (ADR 0192, schema 99).

An installed module is discovered from entry points; it becomes active only
when this instance has an approved enabled row. A fresh database has no rows,
so no module registers and existing instances stay unchanged. Config is a
validated pydantic model; any field whose name looks like a secret must be an
``OpaqueSecretRef`` (refs only), at any depth.

Proposals are append-only once decided, and delegated module decisions have
their own append-only ledger (``research_module_delegated_decisions``) because
the campaign ``delegated_decisions`` table is keyed to a campaign.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from pydantic import BaseModel, ValidationError

from .credential_lease_models import OpaqueSecretRef
from .store import canonical_digest

SECRET_REF_PATTERN = OpaqueSecretRef.__metadata__[0].pattern
# Field names that look like they hold a secret (review 2, M-9: widened). A module with a
# harmless field that matches renames it; failing closed is the point.
SECRET_NAME_RE = re.compile(
    r"(secret|token|password|passwd|passphrase|api_?key|access_?key|credential|private_?key"
    r"|(^|_)auth(_|$)|authorization|bearer|cookie|signing|dsn|conn(ection)?_?str|license_?key"
    r"|(^|_)(key|pat|pin)$)",
    re.I,
)

RESEARCH_MODULE_STATE_TABLE_SQL = """CREATE TABLE research_module_state (
            module_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
            module_version TEXT NOT NULL,
            module_digest TEXT NOT NULL,
            config_json TEXT NOT NULL,
            config_digest TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision >= 1),
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL
        )"""

RESEARCH_MODULE_PROPOSALS_TABLE_SQL = """CREATE TABLE research_module_proposals (
            id TEXT PRIMARY KEY,
            module_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('enable', 'disable', 'configure')),
            status TEXT NOT NULL CHECK (status IN ('proposed', 'approved', 'rejected')),
            config_json TEXT NOT NULL,
            config_digest TEXT NOT NULL,
            module_version TEXT NOT NULL,
            module_digest TEXT NOT NULL,
            proposal_digest TEXT NOT NULL,
            expected_revision INTEGER NOT NULL CHECK (expected_revision >= 0),
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_credential_id TEXT,
            created_org_id TEXT NOT NULL,
            decided_at TEXT,
            decided_by TEXT,
            rationale TEXT,
            approval_class TEXT,
            delegation_id TEXT,
            CHECK ((status = 'proposed') = (decided_at IS NULL))
        )"""

RESEARCH_MODULE_DELEGATED_DECISIONS_TABLE_SQL = """CREATE TABLE
        research_module_delegated_decisions (
            id TEXT PRIMARY KEY CHECK (id GLOB 'mddec_*'),
            delegation_id TEXT NOT NULL REFERENCES approval_delegations(id),
            org_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            proposal_id TEXT NOT NULL REFERENCES research_module_proposals(id),
            module_id TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('approved', 'rejected', 'escalated')),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 300),
            evaluation_json TEXT NOT NULL,
            proposal_digest TEXT NOT NULL,
            actor_principal_id TEXT NOT NULL,
            actor_kind TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""

_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS research_module_proposals_decided_kept
        BEFORE UPDATE ON research_module_proposals
        WHEN OLD.status <> 'proposed'
           OR NEW.id IS NOT OLD.id OR NEW.module_id IS NOT OLD.module_id
           OR NEW.action IS NOT OLD.action OR NEW.config_json IS NOT OLD.config_json
           OR NEW.config_digest IS NOT OLD.config_digest
           OR NEW.module_digest IS NOT OLD.module_digest
           OR NEW.proposal_digest IS NOT OLD.proposal_digest
           OR NEW.expected_revision IS NOT OLD.expected_revision
           OR NEW.created_by IS NOT OLD.created_by
           OR NEW.created_credential_id IS NOT OLD.created_credential_id
        BEGIN SELECT RAISE(ABORT, 'research module proposals are kept once decided'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_module_proposals_no_delete
        BEFORE DELETE ON research_module_proposals
        BEGIN SELECT RAISE(ABORT, 'research module proposals are kept'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_module_state_no_delete
        BEFORE DELETE ON research_module_state
        BEGIN SELECT RAISE(ABORT, 'research module state rows are kept'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_module_delegated_decisions_no_update
        BEFORE UPDATE ON research_module_delegated_decisions
        BEGIN SELECT RAISE(ABORT, 'module delegated decisions are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_module_delegated_decisions_no_delete
        BEFORE DELETE ON research_module_delegated_decisions
        BEGIN SELECT RAISE(ABORT, 'module delegated decisions are append-only'); END""",
)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def create_research_module_state_schema(connection: sqlite3.Connection) -> None:
    """Idempotent. Additive tables for instance module state, proposals, and the ledger."""
    if not _has_table(connection, "research_module_state"):
        connection.execute(RESEARCH_MODULE_STATE_TABLE_SQL)
    if not _has_table(connection, "research_module_proposals"):
        connection.execute(RESEARCH_MODULE_PROPOSALS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_module_proposals_by_module "
            "ON research_module_proposals(module_id, created_at, id)"
        )
    if not _has_table(connection, "research_module_delegated_decisions"):
        connection.execute(RESEARCH_MODULE_DELEGATED_DECISIONS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_module_delegated_decisions_by_delegation "
            "ON research_module_delegated_decisions(delegation_id, created_at)"
        )
    for trigger in _TRIGGERS:
        connection.execute(trigger)
    # ADR 0194 / ADR 0341: experiment definitions and the attempt ledger share
    # this unreleased migration (no schema number of their own).
    from .attempt_ledger import create_attempt_ledger_schema
    from .research_experiments import create_experiment_definition_schema

    create_experiment_definition_schema(connection)
    create_attempt_ledger_schema(connection)
    # ADR 0199: data ingest and cut requests share it too (unreleased; no new number).
    from .research_data_commands import create_research_data_schema

    create_research_data_schema(connection)


def config_schema_for(model: type[BaseModel] | None) -> dict[str, Any] | None:
    """JSON Schema for a module config model, or None when the module has no configuration."""
    if model is None or not model.model_fields:
        return None
    return model.model_json_schema()


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return schema.get("$defs", {}).get(ref.split("/")[-1], {})
    return node


def _is_secret_ref(schema: dict[str, Any], node: dict[str, Any]) -> bool:
    node = _resolve(schema, node)
    if "anyOf" in node:
        members = [m for m in node["anyOf"] if _resolve(schema, m).get("type") != "null"]
        return bool(members) and all(_is_secret_ref(schema, m) for m in members)
    if node.get("type") == "array":
        return _is_secret_ref(schema, node.get("items", {}))
    return node.get("type") == "string" and node.get("pattern") == SECRET_REF_PATTERN


def _free_form(schema: dict[str, Any], node: dict[str, Any]) -> bool:
    """A value whose keys or type the schema does not fix (``dict[str, Any]``, ``Any``, an
    object with open ``additionalProperties``): a secret could hide under any name in it."""
    node = _resolve(schema, node)
    if "anyOf" in node:
        return any(_free_form(schema, member) for member in node["anyOf"])
    kind = node.get("type")
    if kind is None and "const" not in node and "enum" not in node:
        return True
    if kind == "array":
        return _free_form(schema, node.get("items", {}))
    if kind == "object":
        extra = node.get("additionalProperties", True if not node.get("properties") else False)
        return extra is not False
    return False


def secret_field_problems(model: type[BaseModel] | None) -> list[str]:
    """Secret-looking fields (any depth) that are not ``OpaqueSecretRef``, and free-form
    fields where a secret could hide under any name (review 2, M-9)."""
    if model is None or not model.model_fields:
        return []
    schema = model.model_json_schema()
    problems: list[str] = []
    seen: set[int] = set()

    def walk(node: dict[str, Any], path: str) -> None:
        node = _resolve(schema, node)
        if id(node) in seen:
            return
        seen.add(id(node))
        for name, prop in (node.get("properties") or {}).items():
            here = f"{path}.{name}" if path else name
            if SECRET_NAME_RE.search(name) and not _is_secret_ref(schema, prop):
                problems.append(here)
            elif _free_form(schema, prop):
                problems.append(here + " (free-form)")
            target = _resolve(schema, prop)
            for member in [target, *target.get("anyOf", []), target.get("items", {})]:
                member = _resolve(schema, member)
                if member.get("properties"):
                    walk(member, here)

    walk(schema, "")
    return problems


def validate_module_config(
    model: type[BaseModel] | None, config: dict[str, Any] | None
) -> tuple[dict[str, Any], str]:
    """Validate config, fill defaults, and return (canonical dict, digest).

    A field whose name looks like a secret, at any depth, must be an ``OpaqueSecretRef``:
    a config model that would store a raw secret is refused outright.
    """
    payload = {} if config is None else config
    if not isinstance(payload, dict):
        raise ValueError("module config must be an object")
    if model is None:
        if payload:
            raise ValueError("this module does not accept configuration")
        dumped: dict[str, Any] = {}
        return dumped, canonical_digest(dumped)
    problems = secret_field_problems(model)
    if problems:
        raise ValueError(
            "module config fields that hold secrets must be secret refs, and no field may be "
            "free-form: " + ", ".join(problems)
        )
    try:
        parsed = model.model_validate(payload)
    except ValidationError as error:
        raise ValueError(f"invalid module config: {error}") from error
    dumped = parsed.model_dump(mode="json")
    return dumped, canonical_digest(dumped)


def enabled_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _has_table(connection, "research_module_state"):
        return []
    rows = connection.execute(
        """SELECT module_id, enabled, module_version, module_digest, config_json,
                  config_digest, revision, updated_at, updated_by
           FROM research_module_state ORDER BY module_id"""
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        item["config"] = json.loads(item.pop("config_json"))
        result.append(item)
    return result


def enabled_module_ids(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(row["module_id"] for row in enabled_rows(connection) if row["enabled"])


def get_state(connection: sqlite3.Connection, module_id: str) -> dict[str, Any] | None:
    for row in enabled_rows(connection):
        if row["module_id"] == module_id:
            return row
    return None


def module_decision_rows(
    connection: sqlite3.Connection,
    *,
    delegation_id: str | None = None,
    project_id: str | None = None,
    org_id: str | None = None,
    escalated_only: bool = False,
    undecided_only: bool = False,
    actor_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Delegated module decisions in the shape of the owner's escalation and delegation views
    (review 2, H-7). ``actor_id`` limits the rows to ones that caller triggered (agents);
    ``undecided_only`` leaves out a proposal that was since approved or rejected, by any route."""
    if not _has_table(connection, "research_module_delegated_decisions"):
        return []
    clauses, args = [], []
    for column, value in (
        ("delegation_id", delegation_id),
        ("project_id", project_id),
        ("org_id", org_id),
        ("actor_principal_id", actor_id),
    ):
        if value is not None:
            clauses.append(f"{column}=?")
            args.append(value)
    if escalated_only:
        clauses.append("outcome='escalated'")
    if undecided_only:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM research_module_proposals s "
            "WHERE s.id=research_module_delegated_decisions.proposal_id AND s.status<>'proposed')"
        )
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = connection.execute(
        f"""SELECT * FROM research_module_delegated_decisions{where}
        ORDER BY created_at DESC, rowid DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "delegation_id": row["delegation_id"],
            "subject_kind": "module",
            "subject_id": row["proposal_id"],
            "campaign_id": None,
            "kind": "module_" + row["action"],
            "module_id": row["module_id"],
            "action": row["action"],
            "outcome": row["outcome"],
            "reasons": (row["reason"] or "").split(",") if row["reason"] else [],
            "evaluation": json.loads(row["evaluation_json"]),
            "actor_principal_id": row["actor_principal_id"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


_TERMINAL_CAMPAIGN = ("succeeded", "stopped", "failed", "cancelled")


def module_campaign_impact(
    connection: sqlite3.Connection,
    module_id: str,
    action: str,
    *,
    module_digest: str | None = None,
    config_digest: str | None = None,
) -> dict[str, Any]:
    """Which live campaigns and active standing approvals a module change would stop
    (review 2, H-8). A pinned run fails when its module is disabled or its pinned module or
    config digest no longer matches; a standing approval stops starting."""

    def stops(spec: dict[str, Any]) -> bool:
        if action == "disable":
            return True
        return spec.get("module_digest") != module_digest or (
            spec.get("config_digest") is not None and spec.get("config_digest") != config_digest
        )

    campaigns: list[dict[str, Any]] = []
    if _has_table(connection, "campaigns"):
        marks = ",".join("?" for _ in _TERMINAL_CAMPAIGN)
        for row in connection.execute(
            f"""SELECT id, project_id, status, spec_json FROM campaigns
            WHERE json_extract(spec_json, '$.module_id')=? AND status NOT IN ({marks})
            ORDER BY created_at, id""",
            (module_id, *_TERMINAL_CAMPAIGN),
        ):
            spec = json.loads(row["spec_json"])
            campaigns.append(
                {
                    "campaign_id": row["id"],
                    "project_id": row["project_id"],
                    "status": row["status"],
                    "stops": stops(spec),
                }
            )
    standing: list[dict[str, Any]] = []
    if _has_table(connection, "campaign_standing_approvals"):
        for row in connection.execute(
            """SELECT id, project_id, spec_json FROM campaign_standing_approvals
            WHERE json_extract(spec_json, '$.module_id')=? AND status='active'
            ORDER BY id""",
            (module_id,),
        ):
            spec = json.loads(row["spec_json"])
            standing.append(
                {
                    "standing_approval_id": row["id"],
                    "project_id": row["project_id"],
                    "stops": stops(spec),
                }
            )
    return {
        "campaigns": campaigns,
        "standing_approvals": standing,
        "stops_campaigns": sum(1 for item in campaigns if item["stops"]),
        "stops_standing_approvals": sum(1 for item in standing if item["stops"]),
    }


def impact_counts(impact: dict[str, Any]) -> dict[str, Any]:
    """The impact without campaign ids (what an agent reader sees)."""
    return {
        "stops_campaigns": impact["stops_campaigns"],
        "stops_standing_approvals": impact["stops_standing_approvals"],
    }
