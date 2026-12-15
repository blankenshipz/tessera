"""``as_of_cursor`` for agent tool reads (ADR 0201): a store clock the control plane can serve.

SQLite keeps no history, so a cursor cannot rebuild old state. What it can do honestly is say
whether a read's inputs have changed since a cursor. Triggers on every table a cursor-served
read depends on advance the owning organization's monotonic clock (``agent_state_clocks``) and
stamp the changed resource key with the new value (``agent_state_versions``). A read *as of*
cursor ``c`` is served only when ``c`` is not ahead of the caller's organization clock and none
of the read's resource keys changed after ``c``; the current data then *is* the data at ``c``.
Otherwise the read refuses with ``cursor_unavailable``; it never answers silently with fresher
data. Without a cursor a read answers at the organization's head and echoes it.

The clock is per organization, so one tenant's writes never move, reveal or invalidate another
tenant's cursor. Keys: ``campaign:<id>`` for one campaign's rows, ``research:<project_id>`` for
one project's research and result rows, ``events`` for an edit or delete of the append-only
event log. A row whose organization or key cannot be derived (a child row deleted after its
parent) stamps ``campaign:*`` or ``research:*`` in every organization: fail closed, never a
missed change. Access is still checked live on every read; the cursor only pins content.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from typing import Any

from .tool_registry import ToolRefused

CURSOR_PREFIX = "tc1."
_CURSOR = re.compile(r"^tc1\.(0|[1-9][0-9]{0,17})$")
_MAX_ATTEMPTS = 3

# Tables the campaign status read (``CampaignStore.get_campaign``) reads, keyed per campaign.
CAMPAIGN_TABLES = (
    "campaign_approvals",
    "campaign_holdout_claims",
    "campaign_salad_attempts",
    "campaign_salad_stages",
    "campaign_stage_attempts",
    "campaign_stages",
    "campaign_step_intents",
    "campaigns",
)
# Research tables the campaign status read also reads (``pending_human_approval`` joins a Salad
# stage's study source for its verdict). They are keyed per project, not per campaign, so a
# campaign read also depends on its project's research key (``campaign_resources``): any research
# change in the project refuses an older campaign cursor. Coarse, and never a missed change.
CAMPAIGN_RESEARCH_TABLES = ("research_sources",)
# Tables the result summaries (``AgentResultStore``: experiment and program sections, budgets,
# program history, gate evidence, staging) read, keyed as one ``research`` resource. A superset:
# every research, gate and experiment-budget table today; the coverage test fails on any other.
RESEARCH_TABLES = (
    "artifact_manifests",
    "decision_requests",
    "execution_grants",
    "execution_result_acceptances",
    "execution_result_checkpoints",
    "experiment_budget_bound_resolutions",
    "experiment_budget_entries",
    "experiment_budget_releases",
    "experiment_budget_reservations",
    "experiment_budgets",
    "gate_attempt_split_bindings",
    "gate_ingested_rows",
    "gate_leakage_audits",
    "gate_metric_records",
    "gate_paired_groups",
    "gate_paired_members",
    "gate_replicate_groups",
    "gate_replicate_members",
    "gate_research_program_outcomes",
    "gate_research_programs",
    "gate_split_lock_members",
    "gate_split_locks",
    "research_admitted_attempt_artifacts",
    "research_admitted_attempt_measurements",
    "research_admitted_conclusion_evidence",
    "research_attempt_artifacts",
    "research_attempt_measurements",
    "research_attempt_result_assessments",
    "research_conclusion_amendments",
    "research_conclusion_evidence",
    "research_conclusion_lineage",
    "research_conclusions",
    "research_corrections",
    "research_experiment_admitted_attempt_resolutions",
    "research_experiment_admitted_attempt_states",
    "research_experiment_admitted_attempts",
    "research_experiment_attempts",
    "research_experiment_designs",
    "research_experiment_variants",
    "research_experiments",
    "research_finding_sources",
    "research_finding_variants",
    "research_findings",
    "research_sources",
    "research_studies",
    "research_variants",
    "task_revisions",
)
# Event types a result summary reads from the event log.
RESEARCH_EVENT_TYPES = (
    "decision_requested",
    "execution.egress_journal_recorded",
    "snapshot.staged_from_artifacts",
)
# Tables that only decide access. Access is re-checked live on every read, so they are not
# content dependencies of a cursor.
ACCESS_TABLES = frozenset({"credentials", "principals", "projects", "external_agent_scopes"})


# How each tracked row reaches its project: hops ``(column, parent table, read)``. The first hop
# looks up ``parent table`` by ``id = row.column`` and reads ``read``; each later hop starts from
# the value the previous one read, and the last reads ``project_id``. A research table with
# neither a ``project_id`` column nor a path refuses to get triggers, so a new dependency table
# cannot be stamped with no tenant.
_EXPERIMENT = (("experiment_id", "research_experiments", "project_id"),)
_ADMITTED = (("attempt_id", "research_experiment_admitted_attempts", "experiment_id"),)
_VARIANT = (("variant_id", "research_experiment_variants", "experiment_id"),)
_CONCLUSION = (("conclusion_id", "research_conclusions", "experiment_id"),)
_STUDY = (("study_id", "research_studies", "project_id"),)
_FINDING = (("finding_id", "research_findings", "study_id"),)
_ATTEMPT = (("attempt_id", "research_experiment_attempts", "variant_id"),)
PROJECT_PATHS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "execution_result_acceptances": (
        ("checkpoint_id", "execution_result_checkpoints", "project_id"),
    ),
    "experiment_budget_bound_resolutions": _EXPERIMENT,
    "experiment_budget_entries": _EXPERIMENT,
    "experiment_budget_releases": _EXPERIMENT,
    "experiment_budget_reservations": _EXPERIMENT,
    "experiment_budgets": _EXPERIMENT,
    "gate_paired_members": (("group_id", "gate_paired_groups", "project_id"),),
    "gate_replicate_members": (("group_id", "gate_replicate_groups", "project_id"),),
    "gate_research_program_outcomes": (("program_id", "gate_research_programs", "project_id"),),
    "gate_split_lock_members": (("lock_id", "gate_split_locks", "project_id"),),
    "research_admitted_attempt_artifacts": _ADMITTED + _EXPERIMENT,
    "research_admitted_attempt_measurements": _ADMITTED + _EXPERIMENT,
    "research_admitted_conclusion_evidence": _CONCLUSION + _EXPERIMENT,
    "research_attempt_artifacts": _ATTEMPT + _VARIANT + _EXPERIMENT,
    "research_attempt_measurements": _ATTEMPT + _VARIANT + _EXPERIMENT,
    "research_attempt_result_assessments": _ADMITTED + _EXPERIMENT,
    "research_conclusion_amendments": _EXPERIMENT,
    "research_conclusion_evidence": _CONCLUSION + _EXPERIMENT,
    "research_conclusion_lineage": _CONCLUSION + _EXPERIMENT,
    "research_conclusions": _EXPERIMENT,
    "research_corrections": _STUDY,
    "research_experiment_admitted_attempt_resolutions": _ADMITTED + _EXPERIMENT,
    "research_experiment_admitted_attempt_states": _ADMITTED + _EXPERIMENT,
    "research_experiment_admitted_attempts": _EXPERIMENT,
    "research_experiment_attempts": _VARIANT + _EXPERIMENT,
    "research_experiment_designs": _EXPERIMENT,
    "research_experiment_variants": _EXPERIMENT,
    "research_finding_sources": _FINDING + _STUDY,
    "research_finding_variants": _FINDING + _STUDY,
    "research_findings": _STUDY,
    "research_sources": _STUDY,
    "research_variants": _STUDY,
    "task_revisions": (("task_id", "tasks", "project_id"),),
}
# The same for campaign rows: hops from the row to its campaign id.
CAMPAIGN_PATHS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "campaign_salad_attempts": (("attempt_id", "campaign_stage_attempts", "campaign_id"),),
}


def _follow(row: str, hops: tuple[tuple[str, str, str], ...]) -> str:
    """SQL for the value the last hop reads, starting from ``row``."""
    expression = f"{row}.{hops[0][0]}"
    for _, parent, read in hops:
        expression = f"(SELECT {read} FROM {parent} WHERE id = {expression})"
    return expression


def _check_path(
    connection: sqlite3.Connection, table: str, hops: tuple[tuple[str, str, str], ...], last: str
) -> None:
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if hops[0][0] not in columns or hops[-1][2] != last:
        raise RuntimeError(f"cursor path of {table} is broken")
    for index, (_, parent, read) in enumerate(hops):
        parent_columns = {row[1] for row in connection.execute(f"PRAGMA table_info({parent})")}
        follows = index + 1 == len(hops) or hops[index + 1][0] == read
        if "id" not in parent_columns or read not in parent_columns or not follows:
            raise RuntimeError(f"cursor path of {table} is broken at {parent}.{read}")


def _scope(table: str, columns: set[str], row: str) -> tuple[str, str, str]:
    """``(scope, key SQL, org SQL)`` for one tracked table's row alias."""
    if table == "campaigns":
        return "campaign", f"'campaign:' || {row}.id", f"{row}.org_id"
    if table in CAMPAIGN_TABLES:
        if "campaign_id" in columns:
            campaign = f"{row}.campaign_id"
        elif table in CAMPAIGN_PATHS:
            campaign = _follow(row, CAMPAIGN_PATHS[table])
        else:
            raise RuntimeError(f"cursor dependency table has no campaign path: {table}")
        org = (
            f"{row}.org_id"
            if "org_id" in columns
            else f"(SELECT org_id FROM campaigns WHERE id = {campaign})"
        )
        return "campaign", f"'campaign:' || {campaign}", org
    if "project_id" in columns:
        project = f"{row}.project_id"
    elif table in PROJECT_PATHS:
        project = _follow(row, PROJECT_PATHS[table])
    else:
        raise RuntimeError(f"cursor dependency table has no project path: {table}")
    org = (
        f"{row}.org_id"
        if "org_id" in columns
        else f"(SELECT org_id FROM projects WHERE id = {project})"
    )
    return "research", f"'research:' || {project}", org


def _bump(scope: str, key: str, org: str) -> str:
    """Advance the row's organization clock and stamp its key; when the organization or key
    cannot be derived, advance every organization and stamp ``<scope>:*`` (fail closed)."""
    wildcard = f"'{scope}:*'" if scope != "events" else "'events'"
    unknown = f"({org}) IS NULL"
    return (
        "INSERT OR IGNORE INTO agent_state_clocks (org_id, seq) "
        f"SELECT id, 0 FROM organizations WHERE {unknown}; "
        "INSERT OR IGNORE INTO agent_state_clocks (org_id, seq) "
        f"SELECT {org}, 0 WHERE NOT {unknown}; "
        f"UPDATE agent_state_clocks SET seq = seq + 1 WHERE {unknown} OR org_id = {org}; "
        "INSERT OR REPLACE INTO agent_state_versions (org_id, resource, seq) "
        f"SELECT org_id, CASE WHEN {unknown} OR ({key}) IS NULL THEN {wildcard} ELSE {key} END, "
        f"seq FROM agent_state_clocks WHERE {unknown} OR org_id = {org};"
    )


def create_agent_tool_schema(connection: sqlite3.Connection) -> None:
    """The per-organization store clock, its triggers and the expiring preview rows. Additive;
    no row changes."""
    # One statement at a time: ``executescript`` would COMMIT the migration's open transaction.
    for statement in (
        """CREATE TABLE IF NOT EXISTS agent_state_clocks (
            org_id TEXT PRIMARY KEY,
            seq INTEGER NOT NULL CHECK (seq >= 0))""",
        """CREATE TABLE IF NOT EXISTS agent_state_versions (
            org_id TEXT NOT NULL,
            resource TEXT NOT NULL,
            seq INTEGER NOT NULL,
            PRIMARY KEY (org_id, resource))""",
        """CREATE TABLE IF NOT EXISTS agent_tool_previews (
            preview_digest TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            arguments_digest TEXT NOT NULL,
            effect_digest TEXT NOT NULL,
            as_of_cursor TEXT NOT NULL,
            run_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            committed_key TEXT)""",
        """CREATE INDEX IF NOT EXISTS agent_tool_previews_by_expiry
            ON agent_tool_previews (expires_at)""",
    ):
        connection.execute(statement)
    for table in (*CAMPAIGN_TABLES, *RESEARCH_TABLES):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if not columns:
            raise RuntimeError(f"cursor dependency table is missing: {table}")
        if table in PROJECT_PATHS and "project_id" not in columns:
            _check_path(connection, table, PROJECT_PATHS[table], "project_id")
        if table in CAMPAIGN_PATHS and "campaign_id" not in columns:
            _check_path(connection, table, CAMPAIGN_PATHS[table], "campaign_id")
        for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            scope, key, org = _scope(table, columns, row)
            connection.execute(
                f"CREATE TRIGGER IF NOT EXISTS agent_clock_{table}_{event.lower()} "
                f"AFTER {event} ON {table} BEGIN {_bump(scope, key, org)} END"
            )
    campaign_of = "json_extract(NEW.payload_json, '$.campaign_id')"
    types = ", ".join(f"'{kind}'" for kind in RESEARCH_EVENT_TYPES)
    for name, event, when, scope, key, org in (
        (
            "campaign",
            "INSERT",
            f"WHEN {campaign_of} IS NOT NULL",
            "campaign",
            "'campaign:' || " + campaign_of,
            "NEW.org_id",
        ),
        (
            "research",
            "INSERT",
            f"WHEN NEW.event_type IN ({types})",
            "research",
            "'research:' || NEW.project_id",
            "NEW.org_id",
        ),
        ("update", "UPDATE", "", "events", "'events'", "NEW.org_id"),
        ("delete", "DELETE", "", "events", "'events'", "OLD.org_id"),
    ):
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS agent_clock_events_{name} AFTER {event} ON events "
            f"{when} BEGIN {_bump(scope, key, org)} END"
        )


def encode_cursor(seq: int) -> str:
    return f"{CURSOR_PREFIX}{seq}"


def decode_cursor(token: Any) -> int | None:
    if not isinstance(token, str):
        return None
    match = _CURSOR.fullmatch(token)
    return None if match is None else int(match.group(1))


def campaign_resources(campaign_id: str, project_id: str) -> tuple[str, ...]:
    """The keys a campaign status read depends on: the campaign's own rows and, because the
    read joins ``CAMPAIGN_RESEARCH_TABLES``, its project's research rows."""
    return (
        f"campaign:{campaign_id}",
        "campaign:*",
        f"research:{project_id}",
        "research:*",
        "events",
    )


def research_resources(project_id: str) -> tuple[str, ...]:
    return (f"research:{project_id}", "research:*", "events")


# Three triggers per dependency table plus four on the event log.
EXPECTED_TRIGGERS = 3 * (len(CAMPAIGN_TABLES) + len(RESEARCH_TABLES)) + 4


def org_head(connection: sqlite3.Connection, org_id: str) -> int:
    """The organization's clock; 0 before its first tracked change."""
    row = connection.execute(
        "SELECT seq FROM agent_state_clocks WHERE org_id = ?", (org_id,)
    ).fetchone()
    return 0 if row is None else int(row[0])


def _state(
    connection: sqlite3.Connection, org_id: str, resources: Iterable[str]
) -> tuple[int, int]:
    keys = sorted(set(resources))
    # A later migration that rebuilds a table drops its triggers; then the clock no longer sees
    # every change, so no cursor is served at all (fail closed) until they are restored.
    triggers = connection.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'agent_clock_%'"
    ).fetchone()
    if int(triggers[0]) != EXPECTED_TRIGGERS:
        raise _unavailable("The store clock is incomplete; no cursor can be served.")
    marks = ",".join("?" for _ in keys)
    newest = connection.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM agent_state_versions "
        f"WHERE org_id = ? AND resource IN ({marks})",
        (org_id, *keys),
    ).fetchone()
    return org_head(connection, org_id), int(newest[0])


def head_cursor(connect: Callable[[], sqlite3.Connection], org_id: str) -> str:
    connection = connect()
    try:
        return encode_cursor(org_head(connection, org_id))
    finally:
        connection.close()


def _unavailable(detail: str) -> ToolRefused:
    return ToolRefused("cursor_unavailable", detail)


def read_at_cursor(
    connect: Callable[[], sqlite3.Connection],
    resources: Iterable[str],
    read: Callable[[], Any],
    as_of_cursor: str | None = None,
    *,
    org_id: str,
) -> dict[str, Any]:
    """Run ``read`` and return ``{"output", "as_of_cursor"}``, or refuse ``cursor_unavailable``.

    ``org_id`` is the caller's authenticated organization: the cursor is that organization's
    clock and only its resource versions are consulted.

    The resources' versions are read before and after ``read``: a change during the read means
    the answer may mix states, so it is retried at the new head (no cursor) or refused (cursor).
    """
    keys = tuple(resources)
    wanted = None
    if as_of_cursor is not None:
        wanted = decode_cursor(as_of_cursor)
        if wanted is None:
            raise _unavailable("That cursor is not one this control plane issues.")
    for _ in range(_MAX_ATTEMPTS):
        connection = connect()
        try:
            head, newest = _state(connection, org_id, keys)
        finally:
            connection.close()
        if wanted is not None:
            if wanted > head:
                raise _unavailable("That cursor is ahead of this control plane's clock.")
            if newest > wanted:
                raise _unavailable(
                    "The data changed after that cursor and its earlier state is not kept; "
                    "read without a cursor for the current state."
                )
        output = read()
        connection = connect()
        try:
            _, after = _state(connection, org_id, keys)
        finally:
            connection.close()
        if after == newest:
            return {
                "output": output,
                "as_of_cursor": encode_cursor(head if wanted is None else wanted),
            }
        if wanted is not None:
            raise _unavailable("The data changed while it was read at that cursor.")
    raise _unavailable("The data kept changing; no consistent answer could be read.")
