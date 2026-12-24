"""Attempt and error-budget ledger for confirmatory research (ADR 0341).

A program is an optional, domain-neutral record that groups experiments and
confirmatory tests so attempts can be counted across experiments and an ErrorBudget
(from ``tessera_stats``) can be spent honestly. Nothing here is required: with
no program created, experiment locks, campaign admission and receipts behave exactly
as they did before this module.

Per-experiment attempts stay sourced from locked ``experiment_definition_versions`` (ADR 0194:
each lock is an attempt). Cross-experiment *N* for a program is that locked-version
count over every enrolled experiment, plus ledger entries that count toward *N*
(confirmatory tests and
``attempt`` records) that are not ``experiment_lock`` (locks are not
double-counted). *N* is computed across every program in the same experiment
or module family, so opening a new program does not reset the count. A run
recorded on several programs of the family counts once. An owner may exclude a
counted entry or lock only with a recorded reason. Spending reserved slices
follows the front-loaded 4/2/1/1/1/1 order, unless the program was opened with
labelled slices: each of those is spent by name, at its own alpha.

Campaign receipts are read only through
``tessera_control.campaign_receipt_read.load_verified_receipt``. This module
does not import or write ``campaign_receipts``.

Tables are created with the research-module migration (schema 99, renumbered at merge from
94; they take no schema number of their own). Rows are append-only by trigger, and
entries are hash-chained.

Enrollment proposals and recorded scores are append-only companion tables on the
same unreleased migration. Spending a reserved test and approving an enrollment
are owner decisions; this module does not consult a delegation rule.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from tessera_stats.error_budget import ErrorBudget
from tessera_stats.sharpe import DeflatedSharpeResult, deflated_sharpe_ratio

from .approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL, require_decision_actor
from .campaign_receipt_read import load_verified_receipt
from .migrations import GATE_COMPUTE_RECORD_SCHEMA_VERSION
from .research_experiments import current_locked, experiment_versions
from .research_module_commands import _owner_rooted
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    canonical_digest,
    utc_now,
)

GENESIS_HASH = "0" * 64
PROGRAM_KINDS = ("front_loaded", "equal", "custom")
ENTRY_KINDS = (
    "enroll",
    "experiment_lock",
    "confirmatory_test",
    "diagnostic",
    "attempt",
    "receipt_note",
    "exclusion",
)
EntryKind = Literal[
    "enroll",
    "experiment_lock",
    "confirmatory_test",
    "diagnostic",
    "attempt",
    "receipt_note",
    "exclusion",
]
# Kinds that count toward N when recorded on the ledger. experiment_lock is counted
# from the experiment definition tables instead, so it is excluded here to avoid double-counting.
LEDGER_N_KINDS = frozenset({"confirmatory_test", "attempt"})
DEFAULT_TOTAL_ALPHA = 0.10
DEFAULT_MAX_TESTS = 6
DEFAULT_SCHEME = "front_loaded"
MAX_SLICES = 32
# Slack for float rounding when slices are compared with ``total_alpha`` or a plan's.
ALPHA_TOLERANCE = 1e-12
_SLICE_LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}")

BUDGET_EXHAUSTED = "budget_exhausted"
SLICE_ALREADY_SPENT = "slice_already_spent"
SLICE_LABEL_REQUIRED = "slice_label_required"
SLICE_UNKNOWN = "slice_unknown"
ERROR_BUDGET_INVALID = "error_budget_invalid"
BUDGET_DIFFERS_FROM_PLAN = "budget_differs_from_plan"
PROGRAM_NOT_FOUND = "program_not_found"
EXPERIMENT_NOT_ENROLLED = "experiment_not_enrolled"
ALREADY_ENROLLED = "already_enrolled"
ENROLLMENT_ALREADY_PENDING = "enrollment_already_pending"
ENROLLMENT_NOT_PENDING = "enrollment_not_pending"
RECEIPT_MISSING = "receipt_missing"
CHAIN_BROKEN = "ledger_chain_broken"
EXCLUSION_NOT_FOUND = "exclusion_not_found"
ALREADY_EXCLUDED = "already_excluded"
ACTOR_REQUIRED = "actor_required"
REASON_REQUIRED = "reason_required"


class AttemptLedgerRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A ledger write was refused (stable ``code``)."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


class AttemptLedgerCorrupt(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """The hash chain or a trigger-protected row does not verify."""

    def __init__(self, detail: str) -> None:
        self.code = CHAIN_BROKEN
        super().__init__(f"{CHAIN_BROKEN}: {detail}")


# -- actor checks (enforced in these functions, not only at the HTTP layer) -------------------

READ_SCOPE = "experiments:read"
PROPOSE_SCOPE = "experiments:propose"


def _actor_id(actor: Mapping[str, Any]) -> str:
    actor_id = actor.get("id")
    if not isinstance(actor_id, str) or not actor_id:
        raise Forbidden("A live actor is required for this attempt-ledger action.")
    return actor_id


def _require_instance_org(actor: Mapping[str, Any]) -> None:
    if actor.get("org_id") != LOCAL_ORG_ID:
        raise Forbidden("Attempt programs belong to the instance organization.")


def _has_scope(connection: sqlite3.Connection, actor: Mapping[str, Any], action: str) -> None:
    scope = connection.execute(
        "SELECT * FROM external_agent_scopes WHERE credential_id=?",
        (actor.get("credential_id"),),
    ).fetchone()
    if actor.get("role") != "agent" or scope is None:
        raise Forbidden("An enrolled external-agent credential is required.")
    if actor.get("agent_destination") != scope["destination"]:
        raise Forbidden("External-agent destination does not match enrollment.")
    if action not in json.loads(scope["actions_json"]):
        raise Forbidden("External-agent action is outside enrolled scope.")


def require_ledger_reader(connection: sqlite3.Connection, actor: Mapping[str, Any]) -> None:
    if actor.get("kind") == "worker":
        raise Forbidden("Workers cannot read attempt programs.")
    _require_instance_org(actor)
    if actor.get("role") == "agent":
        _has_scope(connection, actor, READ_SCOPE)
    elif actor.get("role") != "human":
        raise Forbidden("A human or an experiments:read agent is required.")


def require_ledger_proposer(connection: sqlite3.Connection, actor: Mapping[str, Any]) -> None:
    if actor.get("kind") == "worker":
        raise Forbidden("Workers cannot propose on attempt programs.")
    _require_instance_org(actor)
    if actor.get("role") == "agent":
        _has_scope(connection, actor, PROPOSE_SCOPE)
    elif actor.get("role") != "human":
        raise Forbidden("A human or an experiments:propose agent is required.")


def require_ledger_owner(connection: sqlite3.Connection, actor: Mapping[str, Any]) -> None:
    if actor.get("kind") == "worker" or actor.get("role") != "human":
        raise Forbidden(
            "Only the instance owner creates a program, enrolls an experiment, "
            "spends a reserved test, or excludes an attempt."
        )
    _require_instance_org(actor)
    require_decision_actor(dict(actor), forbidden=Forbidden)
    if actor.get("kind") == "local_owner":
        if actor.get("parent_id") is not None or actor.get(AUTOMATION_KEY) != (DESKTOP_OWNER_LABEL):
            raise Forbidden(
                "An attempt-ledger decision by the root owner credential must come "
                "from the desktop (automation label desktop-owner) or a human_session."
            )
    elif actor.get("kind") != "human_session":
        raise Forbidden("A human_session of the instance owner is required.")
    if not _owner_rooted(connection, actor.get("credential_id")):
        raise Forbidden("Only the instance owner may take this attempt-ledger action.")


# -- tables (created in the research-module migration, schema 99) -----------------------------

RESEARCH_ATTEMPT_PROGRAMS_TABLE_SQL = """CREATE TABLE research_attempt_programs (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rprog_*'),
            org_id TEXT NOT NULL,
            name TEXT NOT NULL,
            total_alpha REAL NOT NULL CHECK (total_alpha > 0 AND total_alpha < 1),
            max_tests INTEGER NOT NULL CHECK (max_tests >= 1),
            scheme TEXT NOT NULL CHECK (scheme IN ('front_loaded', 'equal', 'custom')),
            slices_json TEXT NOT NULL,
            module_id TEXT,
            family TEXT,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            slice_labels_json TEXT,
            UNIQUE (org_id, name)
        )"""

RESEARCH_ATTEMPT_PROGRAM_EXPERIMENTS_TABLE_SQL = """\
CREATE TABLE research_attempt_program_experiments (
            program_id TEXT NOT NULL REFERENCES research_attempt_programs(id),
            experiment_id TEXT NOT NULL REFERENCES experiment_definitions(id),
            enrolled_at TEXT NOT NULL,
            enrolled_by TEXT NOT NULL,
            PRIMARY KEY (program_id, experiment_id)
        )"""

RESEARCH_ATTEMPT_ENTRIES_TABLE_SQL = """CREATE TABLE research_attempt_entries (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rattempt_*'),
            program_id TEXT NOT NULL REFERENCES research_attempt_programs(id),
            seq INTEGER NOT NULL CHECK (seq >= 1),
            kind TEXT NOT NULL CHECK (kind IN (
                'enroll', 'experiment_lock', 'confirmatory_test', 'diagnostic',
                'attempt', 'receipt_note', 'exclusion'
            )),
            counts_toward_n INTEGER NOT NULL CHECK (counts_toward_n IN (0, 1)),
            experiment_id TEXT REFERENCES experiment_definitions(id),
            content_digest TEXT,
            campaign_id TEXT,
            receipt_digest TEXT,
            test_index INTEGER CHECK (test_index IS NULL OR test_index >= 0),
            slice_spent REAL CHECK (slice_spent IS NULL OR (slice_spent > 0 AND slice_spent < 1)),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 2000),
            payload_json TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            entry_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            UNIQUE (program_id, seq)
        )"""

RESEARCH_ATTEMPT_ENROLLMENT_PROPOSALS_TABLE_SQL = """\
CREATE TABLE research_attempt_enrollment_proposals (
            id TEXT PRIMARY KEY CHECK (id GLOB 'renroll_*'),
            program_id TEXT NOT NULL REFERENCES research_attempt_programs(id),
            experiment_id TEXT NOT NULL REFERENCES experiment_definitions(id),
            status TEXT NOT NULL CHECK (status IN ('proposed', 'approved', 'rejected')),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 2000),
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            decided_at TEXT,
            decided_by TEXT,
            CHECK ((status = 'proposed') = (decided_at IS NULL))
        )"""

RESEARCH_ATTEMPT_PROGRAM_SCORES_TABLE_SQL = """CREATE TABLE research_attempt_program_scores (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rscore_*'),
            program_id TEXT NOT NULL REFERENCES research_attempt_programs(id),
            seq INTEGER NOT NULL CHECK (seq >= 1),
            evidence_class TEXT NOT NULL CHECK (
                evidence_class IN ('live', 'replay', 'revised')
            ),
            role TEXT NOT NULL CHECK (role IN ('gate', 'diagnostic')),
            campaign_id TEXT,
            receipt_digest TEXT,
            n_trials INTEGER NOT NULL CHECK (n_trials >= 1),
            input_digest TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            UNIQUE (program_id, seq)
        )"""

# Gate computes (ADR 0344, schema GATE_COMPUTE_RECORD_SCHEMA_VERSION): one append-only row per
# ``role: gate`` compute that passed auth and resolved its plan, computed or refused. A refused
# row has no result digest and no ordinal; ``plan_compute_ordinal`` counts computed rows under
# the plan digest in any program. Never holds the result or the periods.
RESEARCH_ATTEMPT_SCORE_COMPUTES_TABLE_SQL = """CREATE TABLE research_attempt_score_computes (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rcompute_*'),
            org_id TEXT NOT NULL,
            program_id TEXT NOT NULL REFERENCES research_attempt_programs(id),
            campaign_id TEXT NOT NULL,
            plan_digest TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            result_digest TEXT,
            outcome TEXT NOT NULL CHECK (outcome IN ('computed', 'refused')),
            refusal_code TEXT CHECK (
                refusal_code IS NULL OR length(refusal_code) BETWEEN 1 AND 200
            ),
            n_trials INTEGER NOT NULL CHECK (n_trials >= 1),
            plan_compute_ordinal INTEGER CHECK (
                plan_compute_ordinal IS NULL OR plan_compute_ordinal >= 1
            ),
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_credential_id TEXT,
            CHECK ((outcome = 'computed') = (
                result_digest IS NOT NULL AND refusal_code IS NULL
                AND plan_compute_ordinal IS NOT NULL
            )),
            CHECK ((outcome = 'refused') = (
                result_digest IS NULL AND refusal_code IS NOT NULL
                AND plan_compute_ordinal IS NULL
            ))
        )"""

_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS research_attempt_programs_no_update
        BEFORE UPDATE ON research_attempt_programs
        BEGIN SELECT RAISE(ABORT, 'research attempt programs are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_programs_no_delete
        BEFORE DELETE ON research_attempt_programs
        BEGIN SELECT RAISE(ABORT, 'research attempt programs are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_program_experiments_no_update
        BEFORE UPDATE ON research_attempt_program_experiments
        BEGIN SELECT RAISE(ABORT, 'research attempt program experiments are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_program_experiments_no_delete
        BEFORE DELETE ON research_attempt_program_experiments
        BEGIN SELECT RAISE(ABORT, 'research attempt program experiments are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_entries_no_update
        BEFORE UPDATE ON research_attempt_entries
        BEGIN SELECT RAISE(ABORT, 'research attempt entries are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_entries_no_delete
        BEFORE DELETE ON research_attempt_entries
        BEGIN SELECT RAISE(ABORT, 'research attempt entries are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_enrollment_proposals_decided_kept
        BEFORE UPDATE ON research_attempt_enrollment_proposals
        WHEN OLD.status <> 'proposed'
           OR NEW.id IS NOT OLD.id OR NEW.program_id IS NOT OLD.program_id
           OR NEW.experiment_id IS NOT OLD.experiment_id
           OR NEW.reason IS NOT OLD.reason
           OR NEW.created_at IS NOT OLD.created_at
           OR NEW.created_by IS NOT OLD.created_by
        BEGIN SELECT RAISE(ABORT, 'enrollment proposals are kept once decided'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_enrollment_proposals_no_delete
        BEFORE DELETE ON research_attempt_enrollment_proposals
        BEGIN SELECT RAISE(ABORT, 'enrollment proposals are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_program_scores_no_update
        BEFORE UPDATE ON research_attempt_program_scores
        BEGIN SELECT RAISE(ABORT, 'research attempt program scores are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_program_scores_no_delete
        BEFORE DELETE ON research_attempt_program_scores
        BEGIN SELECT RAISE(ABORT, 'research attempt program scores are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_score_computes_no_update
        BEFORE UPDATE ON research_attempt_score_computes
        BEGIN SELECT RAISE(ABORT, 'research attempt score computes are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_attempt_score_computes_no_delete
        BEFORE DELETE ON research_attempt_score_computes
        BEGIN SELECT RAISE(ABORT, 'research attempt score computes are append-only'); END""",
)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def create_attempt_ledger_schema(connection: sqlite3.Connection) -> None:
    """Idempotent. Additive tables for programs, enrollment, and the hash-chained ledger."""
    if not _has_table(connection, "research_attempt_programs"):
        connection.execute(RESEARCH_ATTEMPT_PROGRAMS_TABLE_SQL)
    if not _has_table(connection, "research_attempt_program_experiments"):
        connection.execute(RESEARCH_ATTEMPT_PROGRAM_EXPERIMENTS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_attempt_program_experiments_by_experiment "
            "ON research_attempt_program_experiments(experiment_id)"
        )
    if not _has_table(connection, "research_attempt_entries"):
        connection.execute(RESEARCH_ATTEMPT_ENTRIES_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_attempt_entries_by_program "
            "ON research_attempt_entries(program_id, seq)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS research_attempt_entries_spent_slice "
            "ON research_attempt_entries(program_id, test_index) "
            "WHERE kind = 'confirmatory_test' AND test_index IS NOT NULL"
        )
    if not _has_table(connection, "research_attempt_enrollment_proposals"):
        connection.execute(RESEARCH_ATTEMPT_ENROLLMENT_PROPOSALS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_attempt_enrollment_proposals_by_program "
            "ON research_attempt_enrollment_proposals(program_id, created_at)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "research_attempt_enrollment_proposals_one_pending "
            "ON research_attempt_enrollment_proposals(program_id, experiment_id) "
            "WHERE status = 'proposed'"
        )
    if not _has_table(connection, "research_attempt_program_scores"):
        connection.execute(RESEARCH_ATTEMPT_PROGRAM_SCORES_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_attempt_program_scores_by_program "
            "ON research_attempt_program_scores(program_id, seq)"
        )
    if not _has_table(connection, "research_attempt_score_computes"):
        connection.execute(RESEARCH_ATTEMPT_SCORE_COMPUTES_TABLE_SQL)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS research_attempt_score_computes_by_plan "
        "ON research_attempt_score_computes(plan_digest, id)"
    )
    # The per-program list read (``list_score_computes``) without a scan of every compute. An
    # index entry ends with the rowid, so ``WHERE program_id=? ORDER BY rowid`` needs no sort.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS research_attempt_score_computes_by_program "
        "ON research_attempt_score_computes(program_id)"
    )
    for trigger in _TRIGGERS:
        connection.execute(trigger)


# -- records ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptProgram:
    id: str
    org_id: str
    name: str
    total_alpha: float
    max_tests: int
    scheme: str
    slices: tuple[float, ...]
    module_id: str | None
    family: str | None
    created_at: str
    created_by: str
    # The slices' names, in the order of ``slices``; ``None`` for a program without labels.
    slice_labels: tuple[str, ...] | None = None

    @property
    def unallocated_alpha(self) -> float:
        """What labelled slices leave of ``total_alpha``. No test can ever spend it."""
        return max(0.0, self.total_alpha - math.fsum(self.slices))

    def budget(self, *, spent_index: tuple[int, ...] = ()) -> ErrorBudget:
        return ErrorBudget(
            total_alpha=self.total_alpha,
            max_tests=self.max_tests,
            scheme=self.scheme,
            slices=self.slices,
            spent_index=spent_index,
        )


@dataclass(frozen=True)
class AttemptEntry:
    id: str
    program_id: str
    seq: int
    kind: str
    counts_toward_n: bool
    experiment_id: str | None
    content_digest: str | None
    campaign_id: str | None
    receipt_digest: str | None
    test_index: int | None
    slice_spent: float | None
    reason: str | None
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at: str
    created_by: str


def _program_id() -> str:
    return "rprog_" + uuid.uuid4().hex


def _entry_id() -> str:
    return "rattempt_" + uuid.uuid4().hex


def _row_program(row: Mapping[str, Any]) -> AttemptProgram:
    slices = tuple(json.loads(row["slices_json"]))
    labels = row["slice_labels_json"]
    return AttemptProgram(
        id=row["id"],
        org_id=row["org_id"],
        name=row["name"],
        total_alpha=float(row["total_alpha"]),
        max_tests=int(row["max_tests"]),
        scheme=row["scheme"],
        slices=tuple(float(s) for s in slices),
        module_id=row["module_id"],
        family=row["family"],
        created_at=row["created_at"],
        created_by=row["created_by"],
        slice_labels=None if labels is None else tuple(json.loads(labels)),
    )


def _row_entry(row: Mapping[str, Any]) -> AttemptEntry:
    return AttemptEntry(
        id=row["id"],
        program_id=row["program_id"],
        seq=int(row["seq"]),
        kind=row["kind"],
        counts_toward_n=bool(row["counts_toward_n"]),
        experiment_id=row["experiment_id"],
        content_digest=row["content_digest"],
        campaign_id=row["campaign_id"],
        receipt_digest=row["receipt_digest"],
        test_index=row["test_index"],
        slice_spent=None if row["slice_spent"] is None else float(row["slice_spent"]),
        reason=row["reason"],
        payload=json.loads(row["payload_json"]),
        prev_hash=row["prev_hash"],
        entry_hash=row["entry_hash"],
        created_at=row["created_at"],
        created_by=row["created_by"],
    )


def _entry_body(
    *,
    program_id: str,
    seq: int,
    kind: str,
    counts_toward_n: bool,
    experiment_id: str | None,
    content_digest: str | None,
    campaign_id: str | None,
    receipt_digest: str | None,
    test_index: int | None,
    slice_spent: float | None,
    reason: str | None,
    payload: dict[str, Any],
    created_at: str,
    created_by: str,
) -> dict[str, Any]:
    return {
        "program_id": program_id,
        "seq": seq,
        "kind": kind,
        "counts_toward_n": bool(counts_toward_n),
        "experiment_id": experiment_id,
        "content_digest": content_digest,
        "campaign_id": campaign_id,
        "receipt_digest": receipt_digest,
        "test_index": test_index,
        "slice_spent": slice_spent,
        "reason": reason,
        "payload": payload,
        "created_at": created_at,
        "created_by": created_by,
    }


def entry_hash_for(prev_hash: str, body: Mapping[str, Any]) -> str:
    return canonical_digest({"prev_hash": prev_hash, "body": dict(body)})


def get_program(connection: sqlite3.Connection, program_id: str) -> AttemptProgram:
    if not _has_table(connection, "research_attempt_programs"):
        raise NotFound("Research attempt program not found.")
    row = connection.execute(
        "SELECT * FROM research_attempt_programs WHERE id=?", (program_id,)
    ).fetchone()
    if row is None:
        raise NotFound("Research attempt program not found.")
    return _row_program(row)


def list_programs(connection: sqlite3.Connection, org_id: str) -> list[AttemptProgram]:
    if not _has_table(connection, "research_attempt_programs"):
        return []
    rows = connection.execute(
        "SELECT * FROM research_attempt_programs WHERE org_id=? ORDER BY created_at, id",
        (org_id,),
    ).fetchall()
    return [_row_program(row) for row in rows]


def _is_alpha(value: Any) -> bool:
    """Whether ``value`` is a finite number in (0, 1); NaN and booleans are not."""
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 < value < 1


def _labelled_budget(
    total_alpha: float | None, slices: Sequence[Mapping[str, Any]]
) -> tuple[ErrorBudget, tuple[str, ...]]:
    """The budget and labels of ``[{"label", "alpha"}, ...]``, in declared order.

    Built directly: ``ErrorBudget.allocate("custom")`` needs the slices to add up to
    ``total_alpha`` exactly, while a labelled program may leave part of it unallocated."""

    def refused(detail: str) -> AttemptLedgerRefused:
        return AttemptLedgerRefused(ERROR_BUDGET_INVALID, detail)

    total = DEFAULT_TOTAL_ALPHA if total_alpha is None else total_alpha
    if not _is_alpha(total):
        raise refused("total_alpha must be a number in (0, 1)")
    if not isinstance(slices, list | tuple) or not 1 <= len(slices) <= MAX_SLICES:
        raise refused(f"a labelled budget needs 1 to {MAX_SLICES} slices")
    labels: list[str] = []
    alphas: list[float] = []
    for item in slices:
        if not isinstance(item, Mapping) or set(item) != {"label", "alpha"}:
            raise refused("each slice is an object with exactly label and alpha")
        label, alpha = item["label"], item["alpha"]
        if not isinstance(label, str) or _SLICE_LABEL.fullmatch(label) is None:
            raise refused("a slice label must match ^[a-z][a-z0-9_]{0,63}$")
        if label in labels:
            raise refused(f"slice label {label!r} is repeated")
        if not _is_alpha(alpha):
            raise refused(f"slice {label!r} needs an alpha in (0, 1)")
        labels.append(label)
        alphas.append(float(alpha))
    if math.fsum(alphas) > total + ALPHA_TOLERANCE:
        raise refused(f"the slices add up to more than total_alpha {total}")
    budget = ErrorBudget(
        total_alpha=float(total), max_tests=len(alphas), scheme="custom", slices=tuple(alphas)
    )
    return budget, tuple(labels)


def create_program(
    connection: sqlite3.Connection,
    actor: Mapping[str, Any],
    *,
    name: str,
    module_id: str | None = None,
    family: str | None = None,
    total_alpha: float | None = None,
    slices: Sequence[Mapping[str, Any]] | None = None,
    now: str | None = None,
) -> AttemptProgram:
    """Open a program with the frozen front-loaded 10% / six-test ErrorBudget, or, given
    ``slices`` (``[{"label", "alpha"}, ...]``), with those labelled slices of ``total_alpha``
    (10% unless given). What the slices leave of it is never spendable.

    The order of unlabelled slices is not chosen by the caller. A different budget is a new
    program, but *N* is still counted across the experiment and module family.
    Owner only.
    """
    require_ledger_owner(connection, actor)
    create_attempt_ledger_schema(connection)
    labels: tuple[str, ...] | None = None
    if slices is not None:
        budget, labels = _labelled_budget(total_alpha, slices)
    elif total_alpha is not None:
        raise AttemptLedgerRefused(
            ERROR_BUDGET_INVALID, "total_alpha is set only together with labelled slices"
        )
    else:
        budget = ErrorBudget.allocate(DEFAULT_TOTAL_ALPHA, DEFAULT_MAX_TESTS, scheme=DEFAULT_SCHEME)
    program_id = _program_id()
    created = now or utc_now()
    try:
        connection.execute(
            """INSERT INTO research_attempt_programs (
                   id, org_id, name, total_alpha, max_tests, scheme, slices_json,
                   module_id, family, created_at, created_by, slice_labels_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                program_id,
                LOCAL_ORG_ID,
                name,
                budget.total_alpha,
                budget.max_tests,
                budget.scheme,
                json.dumps(list(budget.slices)),
                module_id,
                family,
                created,
                _actor_id(actor),
                None if labels is None else json.dumps(list(labels)),
            ),
        )
    except sqlite3.IntegrityError as error:
        raise Conflict("A research attempt program with that name already exists.") from error
    return get_program(connection, program_id)


def _last_entry(connection: sqlite3.Connection, program_id: str) -> AttemptEntry | None:
    row = connection.execute(
        "SELECT * FROM research_attempt_entries WHERE program_id=? ORDER BY seq DESC LIMIT 1",
        (program_id,),
    ).fetchone()
    return None if row is None else _row_entry(row)


def _append(
    connection: sqlite3.Connection,
    program: AttemptProgram,
    *,
    kind: str,
    counts_toward_n: bool,
    created_by: str,
    experiment_id: str | None = None,
    content_digest: str | None = None,
    campaign_id: str | None = None,
    receipt_digest: str | None = None,
    test_index: int | None = None,
    slice_spent: float | None = None,
    reason: str | None = None,
    payload: dict[str, Any] | None = None,
    now: str | None = None,
    entry_id: str | None = None,
) -> AttemptEntry:
    if kind not in ENTRY_KINDS:
        raise ValueError(f"unknown attempt kind {kind!r}")
    payload = json.loads(
        json.dumps({} if payload is None else payload, sort_keys=True, separators=(",", ":"))
    )
    last = _last_entry(connection, program.id)
    if last is not None:
        # Verify the tip before extending the chain.
        _verify_entry(last, last.prev_hash)
    prev_hash = GENESIS_HASH if last is None else last.entry_hash
    seq = 1 if last is None else last.seq + 1
    created = now or utc_now()
    body = _entry_body(
        program_id=program.id,
        seq=seq,
        kind=kind,
        counts_toward_n=counts_toward_n,
        experiment_id=experiment_id,
        content_digest=content_digest,
        campaign_id=campaign_id,
        receipt_digest=receipt_digest,
        test_index=test_index,
        slice_spent=slice_spent,
        reason=reason,
        payload={} if payload is None else payload,
        created_at=created,
        created_by=created_by,
    )
    digest = entry_hash_for(prev_hash, body)
    new_id = entry_id or _entry_id()
    try:
        connection.execute(
            """INSERT INTO research_attempt_entries (
                   id, program_id, seq, kind, counts_toward_n, experiment_id, content_digest,
                   campaign_id, receipt_digest, test_index, slice_spent, reason,
                   payload_json, prev_hash, entry_hash, created_at, created_by
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id,
                program.id,
                seq,
                kind,
                1 if counts_toward_n else 0,
                experiment_id,
                content_digest,
                campaign_id,
                receipt_digest,
                test_index,
                slice_spent,
                reason,
                json.dumps(body["payload"], sort_keys=True, separators=(",", ":")),
                prev_hash,
                digest,
                created,
                created_by,
            ),
        )
    except sqlite3.IntegrityError as error:
        message = str(error).lower()
        if "research_attempt_entries_spent_slice" in message or "test_index" in message:
            raise AttemptLedgerRefused(
                SLICE_ALREADY_SPENT,
                f"program {program.id} has already spent test_index {test_index}",
            ) from error
        raise Conflict("Research attempt entry could not be recorded.") from error
    return AttemptEntry(
        id=new_id,
        program_id=program.id,
        seq=seq,
        kind=kind,
        counts_toward_n=counts_toward_n,
        experiment_id=experiment_id,
        content_digest=content_digest,
        campaign_id=campaign_id,
        receipt_digest=receipt_digest,
        test_index=test_index,
        slice_spent=slice_spent,
        reason=reason,
        payload=body["payload"],
        prev_hash=prev_hash,
        entry_hash=digest,
        created_at=created,
        created_by=created_by,
    )


def _verify_entry(entry: AttemptEntry, expected_prev: str) -> None:
    if entry.prev_hash != expected_prev:
        raise AttemptLedgerCorrupt(
            f"entry {entry.id} prev_hash does not follow the preceding entry"
        )
    body = _entry_body(
        program_id=entry.program_id,
        seq=entry.seq,
        kind=entry.kind,
        counts_toward_n=entry.counts_toward_n,
        experiment_id=entry.experiment_id,
        content_digest=entry.content_digest,
        campaign_id=entry.campaign_id,
        receipt_digest=entry.receipt_digest,
        test_index=entry.test_index,
        slice_spent=entry.slice_spent,
        reason=entry.reason,
        payload=entry.payload,
        created_at=entry.created_at,
        created_by=entry.created_by,
    )
    recomputed = entry_hash_for(entry.prev_hash, body)
    if recomputed != entry.entry_hash:
        raise AttemptLedgerCorrupt(f"entry {entry.id} hash does not match its body")


def list_entries(connection: sqlite3.Connection, program_id: str) -> list[AttemptEntry]:
    """Entries in seq order, with the hash chain verified."""
    if not _has_table(connection, "research_attempt_entries"):
        return []
    rows = connection.execute(
        "SELECT * FROM research_attempt_entries WHERE program_id=? ORDER BY seq",
        (program_id,),
    ).fetchall()
    entries = [_row_entry(row) for row in rows]
    prev = GENESIS_HASH
    expected_seq = 1
    for entry in entries:
        if entry.seq != expected_seq:
            raise AttemptLedgerCorrupt(
                f"program {program_id} is missing seq {expected_seq} (found {entry.seq})"
            )
        _verify_entry(entry, prev)
        prev = entry.entry_hash
        expected_seq += 1
    return entries


def enrolled_experiment_ids(connection: sqlite3.Connection, program_id: str) -> list[str]:
    if not _has_table(connection, "research_attempt_program_experiments"):
        return []
    rows = connection.execute(
        "SELECT experiment_id FROM research_attempt_program_experiments "
        "WHERE program_id=? ORDER BY enrolled_at, experiment_id",
        (program_id,),
    ).fetchall()
    return [row["experiment_id"] for row in rows]


CAMPAIGN_RUNNER_ACTOR = "system:campaign_runner"
# The ``attempt`` entry a gate record appends for the configurations a run says it tried. Only
# the server writes under this actor, so a caller's payload cannot pass for one.
GATE_RECORD_ACTOR = "system:gate_record"
DECLARED_TRIALS_SOURCE = "declared_trials"


def is_declared_trials(entry: AttemptEntry) -> bool:
    """Whether ``entry`` is a server-written ``declared_trials`` entry, not a run."""
    return (
        entry.kind == "attempt"
        and entry.created_by == GATE_RECORD_ACTOR
        and entry.payload.get("source") == DECLARED_TRIALS_SOURCE
    )


def run_outcome(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """``status`` and ``stages_run`` read from a verified receipt (never from mutable rows)."""
    stages = receipt.get("stages") if isinstance(receipt.get("stages"), list) else []
    return {
        "status": receipt.get("status"),
        "stages_run": sum(
            1 for stage in stages if isinstance(stage, dict) and stage.get("attempts")
        ),
    }


def campaign_run_targets(
    connection: sqlite3.Connection, module_id: str | None, experiment_ids: Iterable[str]
) -> dict[str, str | None]:
    """The programs a completed campaign counts on, each with the bound experiment that led to
    it: those enrolling one of ``experiment_ids``, then those of ``module_id`` (``None``)."""
    targets: dict[str, str | None] = {}
    for experiment_id in dict.fromkeys(experiment_ids):
        for program_id in programs_for_experiment(connection, experiment_id):
            targets.setdefault(program_id, experiment_id)
    if module_id is not None:
        for program in connection.execute(
            "SELECT id FROM research_attempt_programs WHERE module_id=? ORDER BY id",
            (module_id,),
        ):
            targets.setdefault(program["id"], None)
    return targets


def record_campaign_run_attempts(
    connection: sqlite3.Connection,
    campaign_id: str,
    *,
    now: str | None = None,
) -> list[AttemptEntry]:
    """Platform patch 3 (ADR 0341): count a completed campaign as an attempt.

    Called by the campaign runner in its completion transaction, after the receipt row is
    written. Like :func:`record_run_attempt` it appends one counting ``attempt`` entry on every
    program that enrolls a bound experiment or names the pinned module, but:

    * it is the runner's own path (``created_by`` is ``system:campaign_runner``), not an
      owner or agent call;
    * it records nothing unless ``load_verified_receipt`` returns the campaign's receipt
      (a missing receipt refuses with ``receipt_missing``; a digest mismatch raises);
    * every terminal outcome counts; the payload also carries the receipt's final ``status``
      and ``stages_run`` (stages with at least one recorded attempt) so analysis can filter
      later without the ledger dropping anything;
    * it is idempotent per attempt: a program that already holds an ``attempt`` entry for
      this ``(campaign_id, receipt_digest)`` is skipped, so a retried completion never
      double-counts.
    """
    if not _has_table(connection, "research_attempt_programs"):
        return []
    row = connection.execute(
        "SELECT spec_json FROM campaigns WHERE id=?", (campaign_id,)
    ).fetchone()
    if row is None:
        raise AttemptLedgerRefused(RECEIPT_MISSING, f"campaign {campaign_id} was not found")
    try:
        spec = json.loads(row["spec_json"])
    except (TypeError, ValueError):
        spec = {}
    spec = spec if isinstance(spec, dict) else {}
    module_id = spec.get("module_id") if isinstance(spec.get("module_id"), str) else None
    experiment_ids = [
        binding["experiment_id"]
        for binding in spec.get("experiments") or ()
        if isinstance(binding, dict) and isinstance(binding.get("experiment_id"), str)
    ]
    if module_id is None and not experiment_ids:
        return []
    verified = load_verified_receipt(connection, campaign_id)
    if verified is None:
        raise AttemptLedgerRefused(
            RECEIPT_MISSING, f"campaign {campaign_id} has no verified receipt"
        )
    outcome = run_outcome(verified.receipt)
    targets = campaign_run_targets(connection, module_id, experiment_ids)
    created = now or utc_now()
    written: list[AttemptEntry] = []
    for program_id, experiment_id in targets.items():
        if (
            connection.execute(
                """SELECT 1 FROM research_attempt_entries WHERE program_id=? AND kind='attempt'
                AND campaign_id=? AND receipt_digest=? AND created_by<>?""",
                (program_id, campaign_id, verified.digest, GATE_RECORD_ACTOR),
            ).fetchone()
            is not None
        ):
            continue
        written.append(
            _append(
                connection,
                get_program(connection, program_id),
                kind="attempt",
                counts_toward_n=True,
                created_by=CAMPAIGN_RUNNER_ACTOR,
                experiment_id=experiment_id,
                campaign_id=campaign_id,
                receipt_digest=verified.digest,
                reason="campaign run",
                payload={
                    "source": "campaign_completion",
                    "module_id": module_id,
                    "campaign_id": campaign_id,
                    **outcome,
                },
                now=created,
            )
        )
    return written


def programs_for_experiment(connection: sqlite3.Connection, experiment_id: str) -> list[str]:
    if not _has_table(connection, "research_attempt_program_experiments"):
        return []
    rows = connection.execute(
        "SELECT program_id FROM research_attempt_program_experiments "
        "WHERE experiment_id=? ORDER BY enrolled_at, program_id",
        (experiment_id,),
    ).fetchall()
    return [row["program_id"] for row in rows]


def _experiment_exists(connection: sqlite3.Connection, experiment_id: str) -> bool:
    if not _has_table(connection, "experiment_definitions"):
        return False
    row = connection.execute(
        "SELECT 1 FROM experiment_definitions WHERE id=?", (experiment_id,)
    ).fetchone()
    return row is not None


def enroll_experiment(
    connection: sqlite3.Connection,
    program_id: str,
    experiment_id: str,
    *,
    actor: Mapping[str, Any],
    now: str | None = None,
) -> AttemptEntry:
    """Permanently enroll an experiment. Its locked versions count toward family *N*."""
    require_ledger_owner(connection, actor)
    program = get_program(connection, program_id)
    if not _experiment_exists(connection, experiment_id):
        raise NotFound(f"Experiment {experiment_id} not found.")
    created = now or utc_now()
    created_by = _actor_id(actor)
    try:
        connection.execute(
            """INSERT INTO research_attempt_program_experiments (
                   program_id, experiment_id, enrolled_at, enrolled_by
               ) VALUES (?, ?, ?, ?)""",
            (program_id, experiment_id, created, created_by),
        )
    except sqlite3.IntegrityError as error:
        raise AttemptLedgerRefused(
            ALREADY_ENROLLED,
            f"experiment {experiment_id} is already enrolled in program {program_id}",
        ) from error
    entry = _append(
        connection,
        program,
        kind="enroll",
        counts_toward_n=False,
        created_by=created_by,
        experiment_id=experiment_id,
        reason="enroll experiment",
        payload={"experiment_id": experiment_id},
        now=created,
    )
    # Catch up any locks that already exist so the chain has a record of them.
    sync_experiment_locks(connection, program_id, actor=actor, now=created)
    return entry


def experiment_attempts(connection: sqlite3.Connection, experiment_id: str) -> int:
    """Per-experiment attempt count: the number of locked versions (ADR 0194)."""
    return sum(
        1 for row in experiment_versions(connection, experiment_id) if row["status"] == "locked"
    )


def program_experiment_attempts(connection: sqlite3.Connection, program_id: str) -> int:
    """Locked versions across every experiment enrolled in the program."""
    return sum(
        experiment_attempts(connection, experiment_id)
        for experiment_id in enrolled_experiment_ids(connection, program_id)
    )


def trial_weight(entry: AttemptEntry) -> int:
    """How many trials a counting entry stands for: its payload's ``trial_weight``, 1 when
    absent. Anything but a positive integer reads as 1, so a payload never lowers *N*."""
    weight = entry.payload.get("trial_weight", 1)
    return weight if type(weight) is int and weight >= 1 else 1


def _counts(entry: AttemptEntry) -> bool:
    return entry.counts_toward_n and entry.kind in LEDGER_N_KINDS


def _run_key(entry: AttemptEntry) -> tuple[str, str | None, bool] | None:
    """What an ``attempt`` entry shares with its copies on sibling programs: the campaign, its
    receipt and whether it is the run or the run's declared trials. ``None`` for an entry that
    names no campaign, and for a confirmatory test, which is a spend of its own program."""
    if entry.kind != "attempt" or entry.campaign_id is None:
        return None
    return entry.campaign_id, entry.receipt_digest, is_declared_trials(entry)


def ledger_extra_attempts(connection: sqlite3.Connection, program_id: str) -> int:
    """The trials of one program's ledger entries that count toward *N* and are not an
    experiment lock."""
    return sum(
        trial_weight(entry) for entry in list_entries(connection, program_id) if _counts(entry)
    )


def family_program_ids(connection: sqlite3.Connection, program_id: str) -> list[str]:
    """Programs that share an enrolled experiment, family name, or module id."""
    seed = get_program(connection, program_id)
    known = {program_id}
    families = {seed.family} if seed.family else set()
    modules = {seed.module_id} if seed.module_id else set()
    experiments = set(enrolled_experiment_ids(connection, program_id))
    changed = True
    while changed:
        changed = False
        if not _has_table(connection, "research_attempt_programs"):
            break
        for row in connection.execute(
            "SELECT id, module_id, family FROM research_attempt_programs"
        ):
            pid = row["id"]
            if pid in known:
                continue
            enrolled = set(enrolled_experiment_ids(connection, pid))
            same_family = row["family"] is not None and row["family"] in families
            same_module = row["module_id"] is not None and row["module_id"] in modules
            if enrolled & experiments or same_family or same_module:
                known.add(pid)
                experiments.update(enrolled)
                if row["family"]:
                    families.add(row["family"])
                if row["module_id"]:
                    modules.add(row["module_id"])
                changed = True
    return sorted(known)


def family_experiment_ids(connection: sqlite3.Connection, program_id: str) -> list[str]:
    experiments: set[str] = set()
    for pid in family_program_ids(connection, program_id):
        experiments.update(enrolled_experiment_ids(connection, pid))
    return sorted(experiments)


def _exclusions(by_program: Mapping[str, list[AttemptEntry]]) -> tuple[set[str], set[str]]:
    """The excluded entry ids and locked version ids. Excluding a run's entry on one program
    also excludes its copies on the family's other programs, whenever they were written."""
    named: set[str] = set()
    versions: set[str] = set()
    for entries in by_program.values():
        for entry in entries:
            if entry.kind != "exclusion":
                continue
            if entry.payload.get("entry_id"):
                named.add(entry.payload["entry_id"])
            if entry.payload.get("version_id"):
                versions.add(entry.payload["version_id"])
    # run key -> the programs on which the owner excluded an entry of that run
    runs: dict[tuple[str, str | None, bool], set[str]] = {}
    for pid, entries in by_program.items():
        for entry in entries:
            key = _run_key(entry) if entry.id in named else None
            if key is not None:
                runs.setdefault(key, set()).add(pid)
    excluded = set(named)
    for pid, entries in by_program.items():
        for entry in entries:
            key = _run_key(entry)
            if key is not None and runs.get(key, set()) - {pid}:
                excluded.add(entry.id)
    return excluded, versions


def _family_entries(
    connection: sqlite3.Connection, program_ids: Iterable[str]
) -> dict[str, list[AttemptEntry]]:
    return {pid: list_entries(connection, pid) for pid in program_ids}


def _family_exclusions(
    connection: sqlite3.Connection, program_ids: list[str]
) -> tuple[set[str], set[str]]:
    return _exclusions(_family_entries(connection, program_ids))


def n_trials(connection: sqlite3.Connection, program_id: str) -> int:
    """Family-wide attempt count for multiple-testing correction (ADR 0341).

    Locked versions of every experiment in the family, plus the ``trial_weight`` of
    confirmatory or generic ``attempt`` entries on any program in the family, minus owner
    exclusions. Experiment locks recorded on the ledger are not added a
    second time. A new program that shares an experiment, family or module
    does not reset *N*, and a run recorded on several of the family's programs counts once:
    at the highest count any one of them holds for it.
    """
    get_program(connection, program_id)
    by_program = _family_entries(connection, family_program_ids(connection, program_id))
    excluded_entries, excluded_versions = _exclusions(by_program)
    locks = 0
    for experiment_id in family_experiment_ids(connection, program_id):
        for row in experiment_versions(connection, experiment_id):
            if row["status"] == "locked" and row["id"] not in excluded_versions:
                locks += 1
    extras = 0
    runs: dict[tuple[str, str | None, bool], int] = {}
    for entries in by_program.values():
        held: dict[tuple[str, str | None, bool], int] = {}
        for entry in entries:
            if not _counts(entry) or entry.id in excluded_entries:
                continue
            key = _run_key(entry)
            if key is None:
                extras += trial_weight(entry)
            else:
                held[key] = held.get(key, 0) + trial_weight(entry)
        for key, count in held.items():
            runs[key] = max(runs.get(key, 0), count)
    return locks + extras + sum(runs.values())


def family_heads(connection: sqlite3.Connection, program_id: str) -> list[list[Any]]:
    """``[program id, last seq, last entry hash]`` for each program of the family: any new
    entry moves it, so equal heads mean an unchanged ledger."""
    heads: list[list[Any]] = []
    for pid in family_program_ids(connection, program_id):
        last = _last_entry(connection, pid)
        heads.append([pid, 0, GENESIS_HASH] if last is None else [pid, last.seq, last.entry_hash])
    return heads


def family_counts_run(
    connection: sqlite3.Connection, program_id: str, campaign_id: str, receipt_digest: str | None
) -> bool:
    """Whether the family's *N* includes this run: an ``attempt`` entry for the campaign and
    receipt, on any of its programs, that the owner did not exclude."""
    return _family_holds(connection, program_id, (campaign_id, receipt_digest, False))


def declared_trials_counted(
    connection: sqlite3.Connection, program_id: str, campaign_id: str, receipt_digest: str | None
) -> bool:
    """Whether the family's *N* already includes this run's declared trials. An entry the owner
    excluded is not in *N*, so it does not count here: a run's own trials always deflate it."""
    return _family_holds(connection, program_id, (campaign_id, receipt_digest, True))


def _family_holds(
    connection: sqlite3.Connection, program_id: str, key: tuple[str, str | None, bool]
) -> bool:
    by_program = _family_entries(connection, family_program_ids(connection, program_id))
    excluded, _ = _exclusions(by_program)
    return any(
        _run_key(entry) == key and entry.id not in excluded
        for entries in by_program.values()
        for entry in entries
    )


def record_declared_trials(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    campaign_id: str,
    receipt_digest: str,
    trials: int,
    now: str | None = None,
) -> list[AttemptEntry]:
    """Count the ``trials`` a scored run declared beyond the run itself, inside the caller's
    write transaction: one ``attempt`` entry of that weight on ``program_id`` and on every
    family program that holds the run. A program that already has one is skipped."""
    if type(trials) is not int or trials < 1:
        raise ValueError("declared trials must be a positive integer")
    created = now or utc_now()
    written: list[AttemptEntry] = []
    for pid in family_program_ids(connection, program_id):
        keys = {_run_key(entry) for entry in list_entries(connection, pid)}
        if (campaign_id, receipt_digest, True) in keys:
            continue
        if pid != program_id and (campaign_id, receipt_digest, False) not in keys:
            continue
        written.append(
            _append(
                connection,
                get_program(connection, pid),
                kind="attempt",
                counts_toward_n=True,
                created_by=GATE_RECORD_ACTOR,
                campaign_id=campaign_id,
                receipt_digest=receipt_digest,
                reason="declared trials",
                payload={
                    "source": DECLARED_TRIALS_SOURCE,
                    "campaign_id": campaign_id,
                    "receipt_digest": receipt_digest,
                    "trial_weight": trials,
                },
                now=created,
            )
        )
    return written


def sync_experiment_locks(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    actor: Mapping[str, Any],
    now: str | None = None,
    authorized_lock: bool = False,
) -> list[AttemptEntry]:
    """Append an ``experiment_lock`` entry for each enrolled locked version not yet recorded.

    Deduped by ``version_id`` so a later lock of identical content is still chained (L-9).
    ``authorized_lock``: the caller is the lock hook of a lock the experiment governance
    already authorized (owner, delegation, or a lock commit); the entry records it and
    does not count toward N, so it is not an owner-only ledger decision.
    """
    if not authorized_lock:
        require_ledger_owner(connection, actor)
    program = get_program(connection, program_id)
    recorded = {
        entry.payload.get("version_id")
        for entry in list_entries(connection, program_id)
        if entry.kind == "experiment_lock"
    }
    written: list[AttemptEntry] = []
    created = now or utc_now()
    created_by = _actor_id(actor)
    for experiment_id in enrolled_experiment_ids(connection, program_id):
        for row in experiment_versions(connection, experiment_id):
            if row["status"] != "locked":
                continue
            if row["id"] in recorded:
                continue
            written.append(
                _append(
                    connection,
                    program,
                    kind="experiment_lock",
                    counts_toward_n=False,
                    created_by=created_by,
                    experiment_id=experiment_id,
                    content_digest=row["content_digest"],
                    reason="experiment lock",
                    payload={
                        "experiment_id": experiment_id,
                        "version_id": row["id"],
                        "version": row["version"],
                        "content_digest": row["content_digest"],
                    },
                    now=created,
                )
            )
            recorded.add(row["id"])
    return written


def planned_lock_entries(
    connection: sqlite3.Connection, version: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Read-only (lock preview): the ``experiment_lock`` entries
    :func:`record_enrolled_experiment_lock` would append if ``version`` were locked now."""
    planned: list[dict[str, Any]] = []
    for program_id in programs_for_experiment(connection, version["experiment_id"]):
        recorded = {
            entry.payload.get("version_id")
            for entry in list_entries(connection, program_id)
            if entry.kind == "experiment_lock"
        }
        for experiment_id in enrolled_experiment_ids(connection, program_id):
            for row in experiment_versions(connection, experiment_id):
                locked = row["status"] == "locked" or row["id"] == version["id"]
                if not locked or row["id"] in recorded:
                    continue
                planned.append(
                    {
                        "program_id": program_id,
                        "kind": "experiment_lock",
                        "experiment_id": experiment_id,
                        "version_id": row["id"],
                        "version": row["version"],
                        "content_digest": row["content_digest"],
                        "counts_toward_n": False,
                    }
                )
                recorded.add(row["id"])
    return planned


def record_enrolled_experiment_lock(
    connection: sqlite3.Connection,
    version: Mapping[str, Any],
    *,
    actor: Mapping[str, Any],
    now: str | None = None,
    authorized_lock: bool = False,
) -> list[AttemptEntry]:
    """Optional hook: record a just-locked version on every program that enrolled the experiment.

    No-op when the experiment is not enrolled or the ledger tables do not exist, so
    existing lock behaviour is unchanged until a program enrolls the experiment.
    """
    experiment_id = version["experiment_id"]
    if not programs_for_experiment(connection, experiment_id):
        return []
    if not authorized_lock:
        require_ledger_owner(connection, actor)
    written: list[AttemptEntry] = []
    created = now or utc_now()
    for program_id in programs_for_experiment(connection, experiment_id):
        written.extend(
            sync_experiment_locks(
                connection,
                program_id,
                actor=actor,
                now=created,
                authorized_lock=authorized_lock,
            )
        )
    return written


def spent_test_indexes(connection: sqlite3.Connection, program_id: str) -> tuple[int, ...]:
    indexes: list[int] = []
    seen: set[int] = set()
    for entry in list_entries(connection, program_id):
        if entry.kind == "confirmatory_test" and entry.test_index is not None:
            if entry.test_index not in seen:
                indexes.append(entry.test_index)
                seen.add(entry.test_index)
    return tuple(indexes)


def program_budget(connection: sqlite3.Connection, program_id: str) -> ErrorBudget:
    program = get_program(connection, program_id)
    return program.budget(spent_index=spent_test_indexes(connection, program_id))


def spent_slices(
    connection: sqlite3.Connection, program_id: str, campaign_id: str, receipt_digest: str
) -> dict[str, dict[str, Any]]:
    """``{slice label: {"alpha", "entry_id"}}`` for the labelled slices this program spent on
    this campaign and receipt. A spend the owner excluded from *N* is not listed: its alpha
    would be used by a test that no longer counts."""
    program = get_program(connection, program_id)
    if program.slice_labels is None:
        return {}
    excluded, _ = _family_exclusions(connection, family_program_ids(connection, program_id))
    return {
        program.slice_labels[entry.test_index]: {
            "alpha": entry.slice_spent,
            "entry_id": entry.id,
        }
        for entry in list_entries(connection, program_id)
        if entry.kind == "confirmatory_test"
        and entry.test_index is not None
        and entry.campaign_id == campaign_id
        and entry.receipt_digest == receipt_digest
        and entry.id not in excluded
    }


def _planned_allocations(connection: sqlite3.Connection, experiment_id: str) -> list[Any]:
    """Each ``error_budget_allocation`` the experiment's current locked version declares in an
    extension, as stored."""
    version = current_locked(experiment_versions(connection, experiment_id))
    if version is None:
        return []
    content = json.loads(version["content_json"])
    extensions = content.get("extensions") if isinstance(content, dict) else None
    return [
        extension["error_budget_allocation"]
        for extension in (extensions.values() if isinstance(extensions, dict) else ())
        if isinstance(extension, dict) and extension.get("error_budget_allocation") is not None
    ]


def _matches_allocation(program: AttemptProgram, planned: Any) -> bool:
    if program.slice_labels is None or not isinstance(planned, Mapping):
        return False
    try:
        budget, labels = _labelled_budget(planned.get("total_alpha"), planned.get("slices"))
    except AttemptLedgerRefused:
        return False  # a malformed allocation matches no program

    def same(one: float, other: float) -> bool:
        return math.isclose(one, other, rel_tol=0.0, abs_tol=ALPHA_TOLERANCE)

    mine = dict(zip(program.slice_labels, program.slices, strict=True))
    wanted = dict(zip(labels, budget.slices, strict=True))
    return (
        planned.get("total_alpha") is not None
        and same(program.total_alpha, budget.total_alpha)
        and mine.keys() == wanted.keys()
        and all(same(mine[label], wanted[label]) for label in wanted)
    )


def check_planned_budget(
    connection: sqlite3.Connection, program: AttemptProgram, experiment_ids: Iterable[str]
) -> None:
    """Refuse ``budget_differs_from_plan`` unless the program has the total and the labelled
    slices that the locked plan of each experiment declares. A plan without
    ``error_budget_allocation`` asks for nothing."""
    for experiment_id in experiment_ids:
        for planned in _planned_allocations(connection, experiment_id):
            if not _matches_allocation(program, planned):
                raise AttemptLedgerRefused(
                    BUDGET_DIFFERS_FROM_PLAN,
                    f"program {program.id}'s total_alpha and slices are not the "
                    f"error_budget_allocation of experiment {experiment_id}'s locked plan",
                )


def _slice_to_spend(
    program: AttemptProgram, spent: tuple[int, ...], slice_label: str | None
) -> int:
    """The index of the slice a spend uses: the named one of a labelled program, else the next
    in order."""
    if program.slice_labels is None:
        if slice_label is not None:
            raise AttemptLedgerRefused(
                SLICE_UNKNOWN,
                f"program {program.id} has no labelled slices; its slices are spent in order",
            )
        index = next((i for i in range(program.max_tests) if i not in spent), None)
        if index is None:
            raise AttemptLedgerRefused(
                BUDGET_EXHAUSTED,
                f"program {program.id} has already spent its {program.max_tests} reserved tests",
            )
        return index
    if slice_label is None:
        raise AttemptLedgerRefused(
            SLICE_LABEL_REQUIRED,
            f"program {program.id} has labelled slices; name one of "
            f"{', '.join(program.slice_labels)}",
        )
    if slice_label not in program.slice_labels:
        raise AttemptLedgerRefused(
            SLICE_UNKNOWN, f"program {program.id} has no slice {slice_label!r}"
        )
    index = program.slice_labels.index(slice_label)
    if index in spent:
        raise AttemptLedgerRefused(
            SLICE_ALREADY_SPENT, f"program {program.id} has already spent slice {slice_label!r}"
        )
    return index


def spend_test(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    actor: Mapping[str, Any],
    experiment_id: str | None = None,
    campaign_id: str | None = None,
    slice_label: str | None = None,
    reason: str | None = None,
    payload: dict[str, Any] | None = None,
    now: str | None = None,
) -> AttemptEntry:
    """Spend one reserved ErrorBudget slice: the one ``slice_label`` names when the program has
    labelled slices, else the next in front-loaded order, which the caller does not pick.

    The entry always counts toward *N*. When the locked plan of ``experiment_id`` (without
    one, of any enrolled experiment) declares an ``error_budget_allocation``, the program must
    have exactly that budget (``budget_differs_from_plan``).
    If ``campaign_id`` is set, the campaign's terminal receipt is loaded only
    through ``load_verified_receipt`` and its digest is stored on the entry.
    This does not check campaign-spec bindings (deferred to a later linkage
    slice). Owner only.
    """
    require_ledger_owner(connection, actor)
    program = get_program(connection, program_id)
    enrolled = enrolled_experiment_ids(connection, program_id)
    if experiment_id is not None and experiment_id not in enrolled:
        raise AttemptLedgerRefused(
            EXPERIMENT_NOT_ENROLLED,
            f"experiment {experiment_id} is not enrolled in program {program_id}",
        )
    check_planned_budget(
        connection, program, enrolled if experiment_id is None else [experiment_id]
    )
    spent_indexes = spent_test_indexes(connection, program_id)
    test_index = _slice_to_spend(program, spent_indexes, slice_label)
    budget = program.budget(spent_index=spent_indexes)
    spent = budget.spend(test_index)
    entry_payload = {} if payload is None else dict(payload)
    if slice_label is not None:
        entry_payload["slice_label"] = slice_label
    receipt_digest = None
    if campaign_id is not None:
        verified = load_verified_receipt(connection, campaign_id)
        if verified is None:
            raise AttemptLedgerRefused(
                RECEIPT_MISSING, f"campaign {campaign_id} has no verified receipt"
            )
        receipt_digest = verified.digest
    return _append(
        connection,
        program,
        kind="confirmatory_test",
        counts_toward_n=True,
        created_by=_actor_id(actor),
        experiment_id=experiment_id,
        campaign_id=campaign_id,
        receipt_digest=receipt_digest,
        test_index=test_index,
        slice_spent=spent.slice_for(test_index),
        reason=reason or f"spend test {test_index}",
        payload=entry_payload,
        now=now,
    )


def record_attempt(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    kind: EntryKind,
    actor: Mapping[str, Any],
    experiment_id: str | None = None,
    campaign_id: str | None = None,
    reason: str | None = None,
    payload: dict[str, Any] | None = None,
    now: str | None = None,
) -> AttemptEntry:
    """Record a non-budget entry (diagnostic, generic attempt, or receipt note).

    A generic ``attempt`` always counts toward *N*. ``diagnostic`` and
    ``receipt_note`` never do. There is no caller override. Owner only.
    ``confirmatory_test`` must go through :func:`spend_test`. A ``receipt_note``
    or any entry that names a ``campaign_id`` loads the receipt only through
    ``load_verified_receipt``.
    """
    require_ledger_owner(connection, actor)
    if kind == "confirmatory_test":
        raise ValueError("confirmatory_test must be recorded with spend_test")
    if kind == "enroll":
        raise ValueError("enroll must be recorded with enroll_experiment")
    if kind == "experiment_lock":
        raise ValueError("experiment_lock must be recorded with sync_experiment_locks")
    if kind == "exclusion":
        raise ValueError("exclusion must be recorded with exclude_attempt")
    program = get_program(connection, program_id)
    receipt_digest = None
    if campaign_id is not None:
        verified = load_verified_receipt(connection, campaign_id)
        if verified is None:
            raise AttemptLedgerRefused(
                RECEIPT_MISSING, f"campaign {campaign_id} has no verified receipt"
            )
        receipt_digest = verified.digest
    return _append(
        connection,
        program,
        kind=kind,
        counts_toward_n=kind in LEDGER_N_KINDS,
        created_by=_actor_id(actor),
        experiment_id=experiment_id,
        campaign_id=campaign_id,
        receipt_digest=receipt_digest,
        reason=reason,
        payload={} if payload is None else payload,
        now=now,
    )


def deflated_sharpe_for_program(
    connection: sqlite3.Connection,
    program_id: str,
    returns: list[float] | tuple[float, ...],
    *,
    n_trials_override: int | None = None,
) -> DeflatedSharpeResult:
    """Deflated Sharpe using the program's cross-experiment attempt count as *N*.

    *N* must be at least 1 (the current evaluation is an attempt). Pass
    ``n_trials_override`` only in tests; it must be >= the ledger count.
    """
    counted = n_trials(connection, program_id)
    n = counted if n_trials_override is None else n_trials_override
    if n_trials_override is not None and n_trials_override < counted:
        raise ValueError("n_trials_override cannot be less than the ledger attempt count")
    if n < 1:
        raise AttemptLedgerRefused(
            BUDGET_EXHAUSTED,
            f"program {program_id} has no attempts to deflate a Sharpe ratio against",
        )
    return deflated_sharpe_ratio(returns, n_trials=n)


def get_entry(connection: sqlite3.Connection, program_id: str, entry_id: str) -> AttemptEntry:
    get_program(connection, program_id)
    row = connection.execute(
        "SELECT * FROM research_attempt_entries WHERE id=? AND program_id=?",
        (entry_id, program_id),
    ).fetchone()
    if row is None:
        raise NotFound("Research attempt entry not found.")
    return _row_entry(row)


def _labelled_as_dict(program: AttemptProgram) -> dict[str, Any]:
    """The keys only a labelled program has, so any other reads exactly as before."""
    if program.slice_labels is None:
        return {}
    return {
        "slice_labels": list(program.slice_labels),
        "unallocated_alpha": program.unallocated_alpha,
    }


def program_as_dict(program: AttemptProgram) -> dict[str, Any]:
    return {
        "id": program.id,
        "org_id": program.org_id,
        "name": program.name,
        "total_alpha": program.total_alpha,
        "max_tests": program.max_tests,
        "scheme": program.scheme,
        "slices": list(program.slices),
        "created_at": program.created_at,
        "created_by": program.created_by,
        "module_id": program.module_id,
        "family": program.family,
        **_labelled_as_dict(program),
    }


def entry_as_dict(entry: AttemptEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "program_id": entry.program_id,
        "seq": entry.seq,
        "kind": entry.kind,
        "counts_toward_n": entry.counts_toward_n,
        "experiment_id": entry.experiment_id,
        "content_digest": entry.content_digest,
        "campaign_id": entry.campaign_id,
        "receipt_digest": entry.receipt_digest,
        "test_index": entry.test_index,
        "slice_spent": entry.slice_spent,
        "reason": entry.reason,
        "payload": entry.payload,
        "prev_hash": entry.prev_hash,
        "entry_hash": entry.entry_hash,
        "created_at": entry.created_at,
        "created_by": entry.created_by,
    }


def budget_as_dict(
    budget: ErrorBudget, *, trials: int, program: AttemptProgram | None = None
) -> dict[str, Any]:
    """``program`` adds the labels and ``unallocated_alpha`` of a labelled program. Its
    ``remaining_alpha`` still includes the unallocated part, which no test can spend."""
    return {
        "total_alpha": budget.total_alpha,
        "max_tests": budget.max_tests,
        "scheme": budget.scheme,
        "slices": list(budget.slices),
        "spent_index": list(budget.spent_index),
        "spent_alpha": budget.spent_alpha,
        "remaining_alpha": budget.remaining_alpha,
        "remaining_tests": budget.remaining_tests,
        "n_trials": trials,
        **({} if program is None else _labelled_as_dict(program)),
    }


def _proposal_id() -> str:
    return "renroll_" + uuid.uuid4().hex


def _score_id() -> str:
    return "rscore_" + uuid.uuid4().hex


def _row_proposal(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "program_id": row["program_id"],
        "experiment_id": row["experiment_id"],
        "status": row["status"],
        "reason": row["reason"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "decided_at": row["decided_at"],
        "decided_by": row["decided_by"],
    }


def get_enrollment_proposal(
    connection: sqlite3.Connection, program_id: str, proposal_id: str
) -> dict[str, Any]:
    get_program(connection, program_id)
    row = connection.execute(
        "SELECT * FROM research_attempt_enrollment_proposals WHERE id=? AND program_id=?",
        (proposal_id, program_id),
    ).fetchone()
    if row is None:
        raise NotFound("Enrollment proposal not found.")
    return _row_proposal(row)


def list_enrollment_proposals(
    connection: sqlite3.Connection, program_id: str, *, status: str | None = None
) -> list[dict[str, Any]]:
    get_program(connection, program_id)
    if status is not None and status not in {"proposed", "approved", "rejected"}:
        raise ValueError("status must be proposed, approved or rejected")
    if status is None:
        rows = connection.execute(
            "SELECT * FROM research_attempt_enrollment_proposals "
            "WHERE program_id=? ORDER BY created_at, id",
            (program_id,),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM research_attempt_enrollment_proposals "
            "WHERE program_id=? AND status=? ORDER BY created_at, id",
            (program_id, status),
        ).fetchall()
    return [_row_proposal(row) for row in rows]


def propose_enrollment(
    connection: sqlite3.Connection,
    program_id: str,
    experiment_id: str,
    *,
    actor: Mapping[str, Any],
    reason: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Record a pending enrollment. It does not enroll the experiment until approved."""
    require_ledger_proposer(connection, actor)
    create_attempt_ledger_schema(connection)
    get_program(connection, program_id)
    created_by = _actor_id(actor)
    if not _experiment_exists(connection, experiment_id):
        raise NotFound(f"Experiment {experiment_id} not found.")
    if experiment_id in enrolled_experiment_ids(connection, program_id):
        raise AttemptLedgerRefused(
            ALREADY_ENROLLED,
            f"experiment {experiment_id} is already enrolled in program {program_id}",
        )
    created = now or utc_now()
    proposal_id = _proposal_id()
    try:
        connection.execute(
            """INSERT INTO research_attempt_enrollment_proposals (
                   id, program_id, experiment_id, status, reason,
                   created_at, created_by, decided_at, decided_by
               ) VALUES (?, ?, ?, 'proposed', ?, ?, ?, NULL, NULL)""",
            (proposal_id, program_id, experiment_id, reason, created, created_by),
        )
    except sqlite3.IntegrityError as error:
        raise AttemptLedgerRefused(
            ENROLLMENT_ALREADY_PENDING,
            f"a pending enrollment of {experiment_id} already exists in program {program_id}",
        ) from error
    return get_enrollment_proposal(connection, program_id, proposal_id)


def decide_enrollment(
    connection: sqlite3.Connection,
    program_id: str,
    proposal_id: str,
    decision: str,
    *,
    actor: Mapping[str, Any],
    now: str | None = None,
) -> dict[str, Any]:
    """Owner approval enrolls the experiment; a reject leaves the program unchanged."""
    require_ledger_owner(connection, actor)
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    decided_by = _actor_id(actor)
    proposal = get_enrollment_proposal(connection, program_id, proposal_id)
    if proposal["status"] != "proposed":
        raise AttemptLedgerRefused(
            ENROLLMENT_NOT_PENDING,
            f"enrollment proposal {proposal_id} is already {proposal['status']}",
        )
    created = now or utc_now()
    entry = None
    if decision == "approved":
        entry = enroll_experiment(
            connection,
            program_id,
            proposal["experiment_id"],
            actor=actor,
            now=created,
        )
    connection.execute(
        """UPDATE research_attempt_enrollment_proposals
           SET status=?, decided_at=?, decided_by=? WHERE id=?""",
        (decision, created, decided_by, proposal_id),
    )
    resolved = get_enrollment_proposal(connection, program_id, proposal_id)
    if entry is not None:
        resolved["entry"] = entry_as_dict(entry)
    return resolved


def score_result_as_dict(
    result: Any, *, diagnostic: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """JSON form of a ``ScoreResult`` (imported lazily to avoid import cycles).

    ``diagnostic`` (``{label, planned, source_bound}``) is recorded under ``diagnostic`` only
    when given, so existing stored scores and their digests do not move."""
    from .scoring_harness import SliceCriterionResult

    interval = result.interval
    kill = result.kill
    deflated = result.deflated
    body = {
        "evidence_class": result.evidence_class,
        "role": result.role,
        "cost_model": {"bps_per_turn": result.cost_model.bps_per_turn},
        "periods_per_year": result.periods_per_year,
        "periods": list(result.periods),
        "gross_returns": list(result.gross_returns),
        "net_returns": list(result.net_returns),
        "turnovers": list(result.turnovers),
        "net_sharpe": result.net_sharpe,
        "gross_sharpe": result.gross_sharpe,
        "mean_net": result.mean_net,
        "interval": {
            "estimate": interval.estimate,
            "low": interval.low,
            "high": interval.high,
            "level": interval.level,
            "n_resamples": interval.n_resamples,
            "block_size": interval.block_size,
            "method": interval.method,
        },
        "kill": {
            "fired": kill.fired,
            "rule": kill.rule,
            "net_sharpe": kill.net_sharpe,
            "threshold": kill.threshold,
            "cost_bps": kill.cost_bps,
        },
        "deflated": None
        if deflated is None
        else {
            "sharpe": deflated.sharpe,
            "expected_max_sharpe": deflated.expected_max_sharpe,
            "dsr": deflated.dsr,
            "n": deflated.n,
            "n_trials": deflated.n_trials,
            "skewness": deflated.skewness,
            "kurtosis": deflated.kurtosis,
            "sharpe_variance": deflated.sharpe_variance,
            "sharpe_se": deflated.sharpe_se,
        },
        "ci_excludes_zero": result.ci_excludes_zero,
        "detects_edge": result.detects_edge,
    }
    # A reference series records its kind and components; an absolute result keeps exactly
    # the keys above, so existing stored scores and their digests do not move.
    series = getattr(result, "series", "absolute")
    if series != "absolute":
        scales = list(result.reference_scales)
        body["series"] = {
            "kind": series,
            "mean_scale": sum(scales) / len(scales),
            "min_scale": min(scales),
            "max_scale": max(scales),
        }
        body["book_gross_returns"] = list(result.book_gross_returns)
        body["reference_returns"] = list(result.reference_returns)
        body["reference_scales"] = scales
    # Statistic criteria and the combined verdict are recorded only when the plan declares
    # criteria, for the same reason.
    criteria = tuple(getattr(result, "criteria", ()) or ())
    if criteria:
        body["criteria"] = [
            item.as_dict()
            if isinstance(item, SliceCriterionResult)
            else {
                "name": item.name,
                "statistic": item.statistic,
                "estimate": item.estimate,
                "interval": {
                    "estimate": item.interval.estimate,
                    "low": item.interval.low,
                    "high": item.interval.high,
                    "level": item.interval.level,
                    "n_resamples": item.interval.n_resamples,
                    "block_size": item.interval.block_size,
                    "method": item.interval.method,
                },
                "kill_when": item.kill_when,
                "threshold": item.threshold,
                "fired": item.fired,
            }
            for item in criteria
        ]
        body["killed"] = result.killed
    # Likewise each gate term: what the plan set, what was found and the kills it caused.
    terms = getattr(result, "terms", None)
    if terms is not None:
        if terms.cost is not None:
            body["cost"] = terms.cost.as_dict()
        if terms.min_dsr_probability is not None:
            body["min_dsr_probability"] = terms.min_dsr_probability
        if result.stress:
            body["stress"] = [item.as_dict() for item in result.stress]
        if result.capacity is not None:
            body["capacity"] = result.capacity.as_dict()
        if result.concentration is not None:
            body["concentration"] = result.concentration.as_dict()
        if terms.can_kill:
            body["kills"] = [item.as_dict() for item in result.kills]
            body["killed"] = result.killed
    if diagnostic is not None:
        body["diagnostic"] = dict(diagnostic)
    return body


_PLAN_ORDINAL_KEY = "plan_ordinal"
_PLAN_COMPUTES_BEFORE_KEY = "plan_computes_before"


def _gate_scores_under_plan(
    connection: sqlite3.Connection, plan_digest: str, *, before_rowid: int | None = None
) -> int:
    """Gate scores already stored under ``plan_digest`` in any program (review F4).

    Diagnostics carry no binding and never count. ``before_rowid`` limits the count to rows
    stored before one row (rows are append-only, so the order is fixed)."""
    sql = (
        "SELECT COUNT(*) FROM research_attempt_program_scores WHERE role='gate' "
        "AND json_extract(result_json, '$.binding.plan_digest')=?"
    )
    args: tuple[Any, ...] = (plan_digest,)
    if before_rowid is not None:
        sql += " AND rowid<?"
        args = (plan_digest, before_rowid)
    return int(connection.execute(sql, args).fetchone()[0])


def _row_score(row: Mapping[str, Any], connection: sqlite3.Connection) -> dict[str, Any]:
    result = json.loads(row["result_json"])
    binding = result.pop("binding", None) if isinstance(result, dict) else None
    # The ordinal is stored beside the result, outside the digested fields, so a rerun of
    # unchanged inputs names the same result digest. A row stored before the ordinal existed
    # derives it from the append-only rows before it.
    ordinal = result.pop(_PLAN_ORDINAL_KEY, None) if isinstance(result, dict) else None
    # Likewise the gate computes recorded before this score (ADR 0344). A row stored before
    # the compute record existed has none: earlier computes were never recorded.
    computes_before = (
        result.pop(_PLAN_COMPUTES_BEFORE_KEY, None) if isinstance(result, dict) else None
    )
    plan_digest = binding.get("plan_digest") if isinstance(binding, dict) else None
    if ordinal is None and plan_digest is not None:
        ordinal = (
            _gate_scores_under_plan(connection, plan_digest, before_rowid=int(row["rowid"])) + 1
        )
    return {
        "id": row["id"],
        "program_id": row["program_id"],
        "seq": int(row["seq"]),
        "evidence_class": row["evidence_class"],
        "role": row["role"],
        "campaign_id": row["campaign_id"],
        "receipt_digest": row["receipt_digest"],
        "n_trials": int(row["n_trials"]),
        "input_digest": row["input_digest"],
        "result": result,
        # R-7: the plan a gate score was bound to; absent (None) for diagnostic scores.
        "binding": binding,
        # F4: this gate score's ordinal among gate scores under its plan digest (None for a
        # diagnostic), and whether an earlier gate score under that plan exists.
        "plan_ordinal": ordinal,
        "plan_not_first": ordinal is not None and ordinal > 1,
        # ADR 0344: computed (non-refused) gate computes under the plan digest, in any
        # program, recorded before this score; None for a diagnostic or a pre-record row.
        "plan_computes_before": computes_before,
        "created_at": row["created_at"],
        "created_by": row["created_by"],
    }


def list_scores(connection: sqlite3.Connection, program_id: str) -> list[dict[str, Any]]:
    get_program(connection, program_id)
    rows = connection.execute(
        "SELECT rowid, * FROM research_attempt_program_scores WHERE program_id=? ORDER BY seq",
        (program_id,),
    ).fetchall()
    return [_row_score(row, connection) for row in rows]


def get_score(connection: sqlite3.Connection, program_id: str, score_id: str) -> dict[str, Any]:
    get_program(connection, program_id)
    row = connection.execute(
        "SELECT rowid, * FROM research_attempt_program_scores WHERE id=? AND program_id=?",
        (score_id, program_id),
    ).fetchone()
    if row is None:
        raise NotFound("Research attempt score not found.")
    return _row_score(row, connection)


def record_score(
    connection: sqlite3.Connection,
    program_id: str,
    result: Any,
    *,
    actor: Mapping[str, Any],
    input_digest: str,
    campaign_id: str | None = None,
    binding: Mapping[str, Any] | None = None,
    diagnostic: Mapping[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Append a computed score. This does not spend an ErrorBudget slice.

    ``binding`` (a gate score's ``plan_digest`` and ``experiment_id``, R-7) is stored in
    ``result_json`` under ``binding`` so an auditor can read it back; no column is added.
    Only a gate score may carry one: a diagnostic with a binding is refused
    (``score_input_invalid``), and a gate score with ``diagnostic`` information likewise."""
    role = getattr(result, "role", None)
    if binding is not None and role != "gate":
        refused = StoreError("score_input_invalid: only a gate score carries a binding")
        refused.code = "score_input_invalid"
        raise refused
    if diagnostic is not None and role != "diagnostic":
        refused = StoreError("score_input_invalid: only a diagnostic score carries a label")
        refused.code = "score_input_invalid"
        raise refused
    require_ledger_proposer(connection, actor)
    create_attempt_ledger_schema(connection)
    get_program(connection, program_id)
    created_by = _actor_id(actor)
    receipt_digest = None
    if campaign_id is not None:
        verified = load_verified_receipt(connection, campaign_id)
        if verified is None:
            raise AttemptLedgerRefused(
                RECEIPT_MISSING, f"campaign {campaign_id} has no verified receipt"
            )
        receipt_digest = verified.digest
    created = now or utc_now()
    last = connection.execute(
        "SELECT MAX(seq) AS seq FROM research_attempt_program_scores WHERE program_id=?",
        (program_id,),
    ).fetchone()
    seq = 1 if last is None or last["seq"] is None else int(last["seq"]) + 1
    body = score_result_as_dict(result, diagnostic=diagnostic)
    if binding is not None:
        body = {**body, "binding": dict(binding)}
        plan_digest = binding.get("plan_digest")
        if plan_digest is not None:
            # Counted on this connection before the insert, inside the caller's write
            # transaction, so two concurrent records cannot both take the same ordinal.
            body[_PLAN_ORDINAL_KEY] = _gate_scores_under_plan(connection, plan_digest) + 1
            # The same transaction fixes how many gate computes this score came after, so a
            # later compute never changes it (ADR 0344).
            body[_PLAN_COMPUTES_BEFORE_KEY] = gate_computes_under_plan(connection, plan_digest)
    n = (
        int(result.deflated.n_trials)
        if result.deflated is not None
        else max(n_trials(connection, program_id), 1)
    )
    score_id = _score_id()
    connection.execute(
        """INSERT INTO research_attempt_program_scores (
               id, program_id, seq, evidence_class, role, campaign_id, receipt_digest,
               n_trials, input_digest, result_json, created_at, created_by
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            score_id,
            program_id,
            seq,
            result.evidence_class,
            result.role,
            campaign_id,
            receipt_digest,
            n,
            input_digest,
            json.dumps(body, sort_keys=True, separators=(",", ":")),
            created,
            created_by,
        ),
    )
    return get_score(connection, program_id, score_id)


# -- gate-compute record (ADR 0344) ----------------------------------------------------------

COMPUTE_OUTCOMES = ("computed", "refused")
# The list read's note: computes before the record existed were never recorded.
SCORE_COMPUTES_NOTE = (
    f"Gate computes are recorded from schema {GATE_COMPUTE_RECORD_SCHEMA_VERSION} (ADR 0344). "
    "Computes made before that were never recorded, so counts start there; diagnostic "
    "computes are never recorded."
)


def _compute_id() -> str:
    return "rcompute_" + uuid.uuid4().hex


def gate_computes_under_plan(connection: sqlite3.Connection, plan_digest: str) -> int:
    """Computed (non-refused) gate computes recorded under ``plan_digest`` in any program."""
    return int(
        connection.execute(
            "SELECT COUNT(*) FROM research_attempt_score_computes "
            "WHERE plan_digest=? AND outcome='computed'",
            (plan_digest,),
        ).fetchone()[0]
    )


def _row_compute(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "program_id": row["program_id"],
        "campaign_id": row["campaign_id"],
        "plan_digest": row["plan_digest"],
        "input_digest": row["input_digest"],
        "result_digest": row["result_digest"],
        "outcome": row["outcome"],
        "refusal_code": row["refusal_code"],
        "n_trials": int(row["n_trials"]),
        "plan_compute_ordinal": (
            None if row["plan_compute_ordinal"] is None else int(row["plan_compute_ordinal"])
        ),
        "created_at": row["created_at"],
        "created_by": row["created_by"],
    }


def record_score_compute(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    actor: Mapping[str, Any],
    campaign_id: str,
    plan_digest: str,
    input_digest: str,
    n_trials: int,
    result_digest: str | None = None,
    refusal_code: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Append one gate-compute row inside the caller's write transaction (ADR 0344).

    ``result_digest`` given: a computed row, whose ``plan_compute_ordinal`` is counted here
    on the same connection, so two concurrent computes cannot take the same ordinal.
    ``refusal_code`` given: a refused row, with no result digest and no ordinal. Exactly one
    of the two is required. The program's organization must be the caller's."""
    if (result_digest is None) == (refusal_code is None):
        raise ValueError("a compute row is either computed (result_digest) or refused (code)")
    program = get_program(connection, program_id)
    if program.org_id != actor.get("org_id"):
        raise NotFound("Research attempt program not found.")
    ordinal = (
        None if result_digest is None else gate_computes_under_plan(connection, plan_digest) + 1
    )
    compute_id = _compute_id()
    connection.execute(
        """INSERT INTO research_attempt_score_computes (
               id, org_id, program_id, campaign_id, plan_digest, input_digest, result_digest,
               outcome, refusal_code, n_trials, plan_compute_ordinal, created_at, created_by,
               created_credential_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            compute_id,
            program.org_id,
            program_id,
            campaign_id,
            plan_digest,
            input_digest,
            result_digest,
            "refused" if result_digest is None else "computed",
            refusal_code,
            max(int(n_trials), 1),
            ordinal,
            now or utc_now(),
            _actor_id(actor),
            actor.get("credential_id"),
        ),
    )
    row = connection.execute(
        "SELECT * FROM research_attempt_score_computes WHERE id=?", (compute_id,)
    ).fetchone()
    return _row_compute(row)


def list_score_computes(connection: sqlite3.Connection, program_id: str) -> list[dict[str, Any]]:
    """The program's gate-compute rows in the order they were recorded (rows are append-only,
    so rowid order is fixed). Each carries its ordinal under its plan in any program."""
    get_program(connection, program_id)
    rows = connection.execute(
        "SELECT * FROM research_attempt_score_computes WHERE program_id=? ORDER BY rowid",
        (program_id,),
    ).fetchall()
    return [_row_compute(row) for row in rows]


def latest_prerequisite_diagnostic(
    connection: sqlite3.Connection,
    *,
    org_id: str,
    campaign_id: str,
    receipt_digest: str,
    label: str,
    stage: str,
    output: str,
) -> dict[str, Any] | None:
    """The latest stored diagnostic score, in any program of ``org_id``, of this campaign and
    receipt whose ``result.diagnostic`` is ``{label, planned: true, source_bound: true,
    source_stage: stage, source_output: output}`` (ADR 0344), or ``None``."""
    rows = connection.execute(
        """SELECT s.rowid, s.* FROM research_attempt_program_scores s
        JOIN research_attempt_programs p ON p.id = s.program_id
        WHERE p.org_id=? AND s.role='diagnostic' AND s.campaign_id=? AND s.receipt_digest=?
        AND json_extract(s.result_json, '$.diagnostic.label')=?
        ORDER BY s.rowid DESC""",
        (org_id, campaign_id, receipt_digest, label),
    ).fetchall()
    for row in rows:
        score = _row_score(row, connection)
        diagnostic = score["result"].get("diagnostic")
        if (
            isinstance(diagnostic, Mapping)
            and diagnostic.get("label") == label
            and diagnostic.get("planned") is True
            and diagnostic.get("source_bound") is True
            and diagnostic.get("source_stage") == stage
            and diagnostic.get("source_output") == output
        ):
            return score
    return None


def exclude_attempt(
    connection: sqlite3.Connection,
    program_id: str,
    *,
    actor: Mapping[str, Any],
    reason: str,
    entry_id: str | None = None,
    version_id: str | None = None,
    now: str | None = None,
) -> AttemptEntry:
    """Owner-only exclusion of a counting entry or locked version, with a recorded reason.

    The excluded item stays on the chain. *N* subtracts it at read time, with the copies of
    the same run on the family's other programs.
    """
    require_ledger_owner(connection, actor)
    if not (reason or "").strip():
        raise AttemptLedgerRefused(REASON_REQUIRED, "an exclusion requires a recorded reason")
    if (entry_id is None) == (version_id is None):
        raise AttemptLedgerRefused(
            EXCLUSION_NOT_FOUND,
            "an exclusion names exactly one entry_id or version_id",
        )
    program = get_program(connection, program_id)
    family = family_program_ids(connection, program_id)
    excluded_entries, excluded_versions = _family_exclusions(connection, family)
    payload: dict[str, Any]
    if entry_id is not None:
        target = None
        for pid in family:
            try:
                target = get_entry(connection, pid, entry_id)
                break
            except NotFound:
                continue
        if target is None:
            raise AttemptLedgerRefused(
                EXCLUSION_NOT_FOUND, f"entry {entry_id} is not on this program family"
            )
        if target.kind not in LEDGER_N_KINDS or not target.counts_toward_n:
            raise AttemptLedgerRefused(
                EXCLUSION_NOT_FOUND,
                f"entry {entry_id} does not count toward N and cannot be excluded",
            )
        if entry_id in excluded_entries:
            raise AttemptLedgerRefused(ALREADY_EXCLUDED, f"entry {entry_id} is already excluded")
        payload = {"entry_id": entry_id, "kind": target.kind}
    else:
        found = False
        for experiment_id in family_experiment_ids(connection, program_id):
            for row in experiment_versions(connection, experiment_id):
                if row["id"] == version_id and row["status"] == "locked":
                    found = True
                    break
            if found:
                break
        if not found:
            raise AttemptLedgerRefused(
                EXCLUSION_NOT_FOUND,
                f"locked version {version_id} is not on this program family",
            )
        if version_id in excluded_versions:
            raise AttemptLedgerRefused(
                ALREADY_EXCLUDED, f"version {version_id} is already excluded"
            )
        payload = {"version_id": version_id}
    return _append(
        connection,
        program,
        kind="exclusion",
        counts_toward_n=False,
        created_by=_actor_id(actor),
        reason=reason.strip(),
        payload=payload,
        now=now,
    )


def record_run_attempt(
    connection: sqlite3.Connection,
    actor: Mapping[str, Any],
    *,
    module_id: str | None = None,
    experiment_id: str | None = None,
    campaign_id: str | None = None,
    reason: str | None = None,
    now: str | None = None,
) -> list[AttemptEntry]:
    """Hook for later campaign linkage: count a Trading run as an attempt (D-4).

    Appends a counting ``attempt`` entry on every program that enrolls
    ``experiment_id`` or names ``module_id``. This does not read or write
    campaign specs, receipts, approvals, or delegations; `the experiments-linkage slice`
    should call it after a run is admitted. Callers must be the instance owner
    or an agent with ``experiments:propose``.
    """
    if module_id is None and experiment_id is None:
        raise AttemptLedgerRefused(
            EXPERIMENT_NOT_ENROLLED,
            "record_run_attempt requires a module_id or experiment_id",
        )
    if actor.get("role") == "agent":
        require_ledger_proposer(connection, actor)
    else:
        require_ledger_owner(connection, actor)
    if not _has_table(connection, "research_attempt_programs"):
        return []
    targets: list[str] = []
    seen: set[str] = set()
    if experiment_id is not None:
        for program_id in programs_for_experiment(connection, experiment_id):
            if program_id not in seen:
                seen.add(program_id)
                targets.append(program_id)
    if module_id is not None:
        for row in connection.execute(
            "SELECT id FROM research_attempt_programs WHERE module_id=?",
            (module_id,),
        ):
            if row["id"] not in seen:
                seen.add(row["id"])
                targets.append(row["id"])
    written: list[AttemptEntry] = []
    created = now or utc_now()
    receipt_digest = None
    if campaign_id is not None:
        verified = load_verified_receipt(connection, campaign_id)
        if verified is None:
            raise AttemptLedgerRefused(
                RECEIPT_MISSING, f"campaign {campaign_id} has no verified receipt"
            )
        receipt_digest = verified.digest
    created_by = _actor_id(actor)
    for program_id in targets:
        program = get_program(connection, program_id)
        written.append(
            _append(
                connection,
                program,
                kind="attempt",
                counts_toward_n=True,
                created_by=created_by,
                experiment_id=experiment_id,
                campaign_id=campaign_id,
                receipt_digest=receipt_digest,
                reason=reason or "trading run",
                payload={
                    "source": "record_run_attempt",
                    "module_id": module_id,
                    "campaign_id": campaign_id,
                },
                now=created,
            )
        )
    return written
