"""Tables for evidence-based Salad settlement and its true-up (schema 97).

Four new tables; no column of an existing table changes. With the settlement policy off
nothing writes them, so they stay empty and every ledger column is what it was before.

- ``salad_settlement_evidence``: one row per attempt, written with its settlement. It holds
  the evidence bound ("estimated spend") or the closed code saying why there is none. It
  never moves money. No update, no delete.
- ``salad_trueup_periods``: one row per accepted billed period. Append-only.
- ``salad_trueup_releases``: one row per attempt whose counted amount a true-up lowered (or
  confirmed at its hold). Append-only; the primary key makes a second release impossible.
- ``salad_trueup_state``: a singleton with the owner's release enablement and the mismatch
  latch. It is the only one of the four that is updated in place.

Idempotent: shared by the migration and fresh databases so both converge. The small helpers
below write only these tables; the campaign ledger columns are written by
``campaign_settlement`` alone.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

EVIDENCE_TABLE = "salad_settlement_evidence"
PERIODS_TABLE = "salad_trueup_periods"
RELEASES_TABLE = "salad_trueup_releases"
STATE_TABLE = "salad_trueup_state"
APPEND_ONLY_TABLES = (EVIDENCE_TABLE, PERIODS_TABLE, RELEASES_TABLE)

PERIOD_OUTCOMES = ("released", "released_mismatch", "excess")
# Outcomes that lowered (or confirmed) counted amounts, as opposed to adding an excess.
RELEASE_OUTCOMES = frozenset({"released", "released_mismatch"})

_DIGEST = "length({0})=64 AND {0} NOT GLOB '*[^0-9a-f]*'"

_STATEMENTS = (
    # Exactly one of bound_cents and refusal_code is set. estimate_cents and rate_usd are
    # decimal text (never a float); they are evidence, not ledger amounts.
    f"""CREATE TABLE IF NOT EXISTS {EVIDENCE_TABLE} (
    attempt_id TEXT PRIMARY KEY REFERENCES campaign_stage_attempts(id),
    org_id TEXT NOT NULL REFERENCES organizations(id),
    hold_cents INTEGER NOT NULL CHECK(typeof(hold_cents)='integer' AND hold_cents >= 0),
    bound_cents INTEGER CHECK(bound_cents IS NULL OR (typeof(bound_cents)='integer'
        AND bound_cents BETWEEN 1 AND hold_cents)),
    refusal_code TEXT CHECK(refusal_code IS NULL OR length(refusal_code) BETWEEN 1 AND 80),
    estimate_cents TEXT CHECK(estimate_cents IS NULL OR typeof(estimate_cents)='text'),
    rate_usd TEXT CHECK(rate_usd IS NULL OR typeof(rate_usd)='text'),
    uplift_percent INTEGER NOT NULL CHECK(typeof(uplift_percent)='integer'
        AND uplift_percent >= 0),
    tail_seconds INTEGER NOT NULL CHECK(typeof(tail_seconds)='integer' AND tail_seconds >= 0),
    stop_observed_at TEXT,
    billing_scope TEXT CHECK(billing_scope IS NULL OR length(billing_scope) BETWEEN 1 AND 200),
    evidence_digest TEXT NOT NULL CHECK({_DIGEST.format("evidence_digest")}),
    created_at TEXT NOT NULL,
    CHECK((bound_cents IS NULL) <> (refusal_code IS NULL)))""",
    f"""CREATE INDEX IF NOT EXISTS salad_settlement_evidence_by_scope
    ON {EVIDENCE_TABLE}(org_id, billing_scope, stop_observed_at)""",
    f"""CREATE TABLE IF NOT EXISTS {PERIODS_TABLE} (
    period_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL REFERENCES organizations(id),
    billing_scope TEXT NOT NULL CHECK(length(billing_scope) BETWEEN 1 AND 200),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL CHECK(period_end > period_start),
    gross_usage_cents INTEGER NOT NULL CHECK(typeof(gross_usage_cents)='integer'
        AND gross_usage_cents >= 0),
    target_cents INTEGER NOT NULL CHECK(typeof(target_cents)='integer'
        AND target_cents >= gross_usage_cents),
    outcome TEXT NOT NULL CHECK(outcome IN ('released','released_mismatch','excess')),
    request_digest TEXT NOT NULL CHECK({_DIGEST.format("request_digest")}),
    source_reference TEXT NOT NULL CHECK(length(source_reference) BETWEEN 1 AND 500),
    evidence_digest TEXT NOT NULL CHECK({_DIGEST.format("evidence_digest")}),
    actor TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL)""",
    f"""CREATE INDEX IF NOT EXISTS salad_trueup_periods_by_scope
    ON {PERIODS_TABLE}(org_id, billing_scope, period_start, period_end)""",
    f"""CREATE TABLE IF NOT EXISTS {RELEASES_TABLE} (
    attempt_id TEXT PRIMARY KEY REFERENCES campaign_stage_attempts(id),
    period_id TEXT NOT NULL REFERENCES {PERIODS_TABLE}(period_id),
    hold_cents INTEGER NOT NULL CHECK(typeof(hold_cents)='integer' AND hold_cents >= 1),
    bound_cents INTEGER NOT NULL CHECK(typeof(bound_cents)='integer'
        AND bound_cents BETWEEN 1 AND hold_cents),
    released_to_cents INTEGER NOT NULL CHECK(typeof(released_to_cents)='integer'
        AND released_to_cents BETWEEN bound_cents AND hold_cents),
    created_at TEXT NOT NULL)""",
    f"""CREATE INDEX IF NOT EXISTS salad_trueup_releases_by_period
    ON {RELEASES_TABLE}(period_id, attempt_id)""",
    f"""CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    release_enabled_by TEXT REFERENCES principals(id),
    release_enabled_at TEXT,
    latched_reason TEXT CHECK(latched_reason IS NULL OR length(latched_reason) BETWEEN 1 AND 300),
    latched_period_id TEXT REFERENCES {PERIODS_TABLE}(period_id),
    acknowledged_by TEXT REFERENCES principals(id),
    acknowledged_at TEXT,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    CHECK((release_enabled_by IS NULL) = (release_enabled_at IS NULL)),
    CHECK((acknowledged_by IS NULL) = (acknowledged_at IS NULL)))""",
)


def create_salad_trueup_schema(connection: sqlite3.Connection) -> None:
    """Create the four tables, their indexes and the append-only triggers."""
    for statement in _STATEMENTS:
        connection.execute(statement)
    for table in APPEND_ONLY_TABLES:
        for event in ("UPDATE", "DELETE"):
            connection.execute(
                f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{event.lower()}
                BEFORE {event} ON {table}
                BEGIN SELECT RAISE(ABORT,'{table} is append-only'); END"""
            )


def insert_period(connection: sqlite3.Connection, period: Mapping[str, Any], now: str) -> None:
    """Append one accepted period. A second row with the same ``period_id`` raises."""
    connection.execute(
        f"""INSERT INTO {PERIODS_TABLE} (period_id, org_id, billing_scope, period_start,
        period_end, gross_usage_cents, target_cents, outcome, request_digest,
        source_reference, evidence_digest, actor, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            period["period_id"],
            period["org_id"],
            period["billing_scope"],
            period["period_start"],
            period["period_end"],
            period["gross_usage_cents"],
            period["target_cents"],
            period["outcome"],
            period["request_digest"],
            period["source_reference"],
            period["evidence_digest"],
            period["actor"],
            now,
        ),
    )


def read_state(connection: sqlite3.Connection) -> dict[str, Any] | None:
    """The state singleton, or None when nothing was ever enabled or latched."""
    row = connection.execute(f"SELECT * FROM {STATE_TABLE} WHERE singleton=1").fetchone()
    return None if row is None else {key: row[key] for key in row.keys()}  # noqa: SIM118


def release_enabled(state: Mapping[str, Any] | None) -> bool:
    """Whether an owner enablement is recorded. The policy mode is a separate condition."""
    return state is not None and state["release_enabled_at"] is not None


def latched(state: Mapping[str, Any] | None) -> bool:
    """A mismatch latch is set and not yet acknowledged. An acknowledgement fills
    ``acknowledged_by``/``acknowledged_at`` and keeps the reason as the record."""
    return (
        state is not None
        and state["latched_reason"] is not None
        and state["acknowledged_at"] is None
    )


def set_latch(connection: sqlite3.Connection, *, reason: str, period_id: str) -> None:
    """Set the mismatch latch in the caller's transaction, clearing any earlier
    acknowledgement. The enablement fields are left as they are."""
    connection.execute(
        f"""INSERT INTO {STATE_TABLE} (singleton, latched_reason, latched_period_id, revision)
        VALUES (1, ?, ?, 1)
        ON CONFLICT(singleton) DO UPDATE SET latched_reason=excluded.latched_reason,
        latched_period_id=excluded.latched_period_id, acknowledged_by=NULL,
        acknowledged_at=NULL, revision=revision+1""",
        (reason, period_id),
    )
