"""Attempt / error-budget ledger (ADR 0341)."""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic

from tessera_control.api import create_app
from tessera_control.approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL
from tessera_control.attempt_ledger import (
    ALREADY_EXCLUDED,
    BUDGET_EXHAUSTED,
    DEFAULT_MAX_TESTS,
    DEFAULT_TOTAL_ALPHA,
    EXCLUSION_NOT_FOUND,
    REASON_REQUIRED,
    RECEIPT_MISSING,
    AttemptLedgerCorrupt,
    AttemptLedgerRefused,
    create_attempt_ledger_schema,
    create_program,
    deflated_sharpe_for_program,
    enroll_experiment,
    exclude_attempt,
    experiment_attempts,
    family_program_ids,
    list_entries,
    n_trials,
    program_budget,
    record_attempt,
    record_run_attempt,
    score_result_as_dict,
    spend_test,
    sync_experiment_locks,
)
from tessera_control.campaign_receipt_read import VerifiedReceipt
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.migrations import LATEST_SCHEMA_VERSION, RESEARCH_MODULES_SCHEMA_VERSION
from tessera_control.research_modules import reset_modules
from tessera_control.store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    _connect,
    _create_schema,
    canonical_digest,
    initialize_state,
    migrate_state,
)
from tessera_stats.error_budget import ErrorBudget


def _memory():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    _create_schema(connection)
    return connection


def _seed_owner(connection):
    now = "2026-01-01T00:00:00Z"
    if (
        connection.execute("SELECT 1 FROM organizations WHERE id=?", (LOCAL_ORG_ID,)).fetchone()
        is None
    ):
        connection.execute(
            "INSERT INTO organizations (id, name, created_at) VALUES (?, ?, ?)",
            (LOCAL_ORG_ID, "Local personal organization", now),
        )
    principal_id = "prin_owner_test"
    credential_id = "cred_owner_test"
    if (
        connection.execute("SELECT 1 FROM principals WHERE id=?", (principal_id,)).fetchone()
        is None
    ):
        connection.execute(
            """INSERT INTO principals (id, org_id, role, token_hash, revoked_at, created_at)
               VALUES (?, ?, 'human', ?, NULL, ?)""",
            (principal_id, LOCAL_ORG_ID, "a" * 64, now),
        )
        connection.execute(
            """INSERT INTO credentials (
                   id, principal_id, kind, audience, project_id, parent_id,
                   expires_at, revoked_at, created_at, created_by_principal_id
               ) VALUES (?, ?, 'local_owner', 'control', NULL, NULL, NULL, NULL, ?, ?)""",
            (credential_id, principal_id, now, principal_id),
        )
    return {
        "id": principal_id,
        "org_id": LOCAL_ORG_ID,
        "role": "human",
        "kind": "local_owner",
        "credential_id": credential_id,
        "parent_id": None,
        "principal_id": principal_id,
        AUTOMATION_KEY: DESKTOP_OWNER_LABEL,
    }


def _seed_agent(connection, *, name: str, actions: list[str]):
    now = "2026-01-01T00:00:00Z"
    principal_id = f"prin_{name}"
    credential_id = f"cred_{name}"
    connection.execute(
        """INSERT INTO principals (id, org_id, role, token_hash, revoked_at, created_at)
           VALUES (?, ?, 'agent', ?, NULL, ?)""",
        (principal_id, LOCAL_ORG_ID, (name + "h").ljust(64, "0")[:64], now),
    )
    connection.execute(
        """INSERT INTO credentials (
               id, principal_id, kind, audience, project_id, parent_id,
               expires_at, revoked_at, created_at, created_by_principal_id
           ) VALUES (?, ?, 'agent', 'control', NULL, NULL, NULL, NULL, ?, ?)""",
        (credential_id, principal_id, now, principal_id),
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS external_agent_scopes (
               credential_id TEXT PRIMARY KEY REFERENCES credentials(id),
               actions_json TEXT NOT NULL,
               destination TEXT NOT NULL
           )"""
    )
    connection.execute(
        """INSERT INTO external_agent_scopes (credential_id, actions_json, destination)
           VALUES (?, ?, 'planner.local')""",
        (credential_id, json.dumps(actions)),
    )
    return {
        "id": principal_id,
        "org_id": LOCAL_ORG_ID,
        "role": "agent",
        "kind": "agent",
        "credential_id": credential_id,
        "parent_id": None,
        "principal_id": principal_id,
        "agent_destination": "planner.local",
        "actions": actions,
    }


def _owner_connection():
    connection = _memory()
    owner = _seed_owner(connection)
    return connection, owner


def _owner_actor(connection):
    row = connection.execute(
        """SELECT c.id AS credential_id, c.principal_id, c.kind, c.parent_id,
                  p.role, p.org_id
           FROM credentials c JOIN principals p ON p.id = c.principal_id
           WHERE c.kind = 'local_owner' AND c.parent_id IS NULL AND c.revoked_at IS NULL"""
    ).fetchone()
    return {
        "id": row["principal_id"],
        "org_id": row["org_id"],
        "role": row["role"],
        "kind": row["kind"],
        "credential_id": row["credential_id"],
        "parent_id": row["parent_id"],
        "principal_id": row["principal_id"],
        AUTOMATION_KEY: DESKTOP_OWNER_LABEL,
    }


def _insert_experiment(connection, suffix: str, *, locks: int = 0):
    experiment_id = "rexp_" + suffix.ljust(32, "0")[:32]
    connection.execute(
        """INSERT INTO experiment_definitions (id, kind, title, org_id, created_at, created_by)
           VALUES (?, 'plan', 'Experiment', ?, '2026-01-01T00:00:00Z', 'owner')""",
        (experiment_id, LOCAL_ORG_ID),
    )
    for version in range(1, locks + 1):
        digest = canonical_digest({"experiment": experiment_id, "version": version})
        connection.execute(
            """INSERT INTO experiment_definition_versions (
                   id, experiment_id, version, status, content_json, content_digest,
                   proposal_digest,
                   amends_version, reason, created_at, created_by, created_org_id,
                   decided_at, decided_by
               ) VALUES (?, ?, ?, 'locked', '{}', ?, ?, ?, ?, '2026-01-01T00:00:00Z', 'owner',
                         ?, '2026-01-01T00:00:01Z', 'owner')""",
            (
                "rexver_" + suffix + f"{version:02d}",
                experiment_id,
                version,
                digest,
                digest,
                None if version == 1 else version - 1,
                None if version == 1 else "amend the locked experiment",
                LOCAL_ORG_ID,
            ),
        )
    return experiment_id


def test_fresh_schema_includes_attempt_ledger_tables():
    connection = _memory()
    try:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name LIKE 'research_attempt%'"
            )
        }
        ours = {
            "research_attempt_programs",
            "research_attempt_program_experiments",
            "research_attempt_entries",
            "research_attempt_enrollment_proposals",
            "research_attempt_program_scores",
        }
        assert ours <= names
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger' "
                "AND name LIKE 'research_attempt%'"
            )
        }
        assert {
            "research_attempt_programs_no_update",
            "research_attempt_programs_no_delete",
            "research_attempt_program_experiments_no_update",
            "research_attempt_program_experiments_no_delete",
            "research_attempt_entries_no_update",
            "research_attempt_entries_no_delete",
            "research_attempt_enrollment_proposals_decided_kept",
            "research_attempt_enrollment_proposals_no_delete",
            "research_attempt_program_scores_no_update",
            "research_attempt_program_scores_no_delete",
        } <= triggers
    finally:
        connection.close()


def test_schema_96_migrates_to_attempt_ledger_tables(tmp_path):
    state = tmp_path / "state"
    database, _header = initialize_state(state)
    connection = _connect(database)
    try:
        for name in (
            "research_attempt_program_scores",
            "research_attempt_enrollment_proposals",
            "research_attempt_entries",
            "research_attempt_program_experiments",
            "research_attempt_programs",
        ):
            connection.execute(f"DROP TABLE {name}")
        connection.execute("UPDATE schema_meta SET schema_version=96")
        connection.commit()
    finally:
        connection.close()
    assert RESEARCH_MODULES_SCHEMA_VERSION == 99 <= LATEST_SCHEMA_VERSION
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    connection = _connect(database)
    try:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name LIKE 'research_attempt%'"
            )
        }
        assert {
            "research_attempt_programs",
            "research_attempt_program_experiments",
            "research_attempt_entries",
            "research_attempt_enrollment_proposals",
            "research_attempt_program_scores",
        } <= names
    finally:
        connection.close()
    assert migrate_state(state) == LATEST_SCHEMA_VERSION


def test_default_program_freezes_the_front_loaded_ten_percent_budget():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        expected = ErrorBudget.allocate(DEFAULT_TOTAL_ALPHA, DEFAULT_MAX_TESTS)
        assert program.total_alpha == 0.10
        assert program.max_tests == 6
        assert program.scheme == "front_loaded"
        assert program.slices == expected.slices
        assert program.slices == pytest.approx((0.04, 0.02, 0.01, 0.01, 0.01, 0.01))
        budget = program.budget()
        assert budget.remaining_tests == 6
        assert budget.remaining_alpha == pytest.approx(0.10)
    finally:
        connection.close()


def test_programs_and_entries_are_append_only():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE research_attempt_programs SET name='other' WHERE id=?", (program.id,)
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM research_attempt_programs WHERE id=?", (program.id,))
        experiment_id = _insert_experiment(connection, "aa", locks=0)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM research_attempt_program_experiments")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE research_attempt_entries SET reason='edit' WHERE program_id=?",
                (program.id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM research_attempt_entries")
    finally:
        connection.close()


def test_hash_chain_verifies_and_detects_tampering():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        record_attempt(
            connection,
            program.id,
            kind="attempt",
            actor=owner,
            payload={"note": "first"},
        )
        record_attempt(
            connection,
            program.id,
            kind="diagnostic",
            actor=owner,
            payload={"note": "second"},
        )
        entries = list_entries(connection, program.id)
        assert [entry.seq for entry in entries] == [1, 2]
        assert entries[0].prev_hash == "0" * 64
        assert entries[1].prev_hash == entries[0].entry_hash
        connection.execute("DROP TRIGGER research_attempt_entries_no_update")
        connection.execute(
            "UPDATE research_attempt_entries SET payload_json=? WHERE seq=1",
            (json.dumps({"note": "tampered"}),),
        )
        with pytest.raises(AttemptLedgerCorrupt, match="ledger_chain_broken"):
            list_entries(connection, program.id)
    finally:
        connection.close()


def test_cross_experiment_attempts_count_locked_versions_and_extra_ledger_entries():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        first = _insert_experiment(connection, "bb", locks=2)
        second = _insert_experiment(connection, "cc", locks=1)
        enroll_experiment(connection, program.id, first, actor=owner)
        enroll_experiment(connection, program.id, second, actor=owner)
        assert experiment_attempts(connection, first) == 2
        assert experiment_attempts(connection, second) == 1
        assert n_trials(connection, program.id) == 3
        # Lock entries are recorded for the chain but not double-counted.
        locks = [
            entry
            for entry in list_entries(connection, program.id)
            if entry.kind == "experiment_lock"
        ]
        assert len(locks) == 3
        spend_test(connection, program.id, actor=owner, experiment_id=first)
        assert n_trials(connection, program.id) == 4
        record_attempt(connection, program.id, kind="diagnostic", actor=owner)
        assert n_trials(connection, program.id) == 4
        record_attempt(connection, program.id, kind="attempt", actor=owner)
        assert n_trials(connection, program.id) == 5
    finally:
        connection.close()


def test_spend_test_consumes_slices_and_refuses_past_budget():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        first = spend_test(connection, program.id, actor=owner, payload={"gate": "A"})
        assert first.test_index == 0
        assert first.slice_spent == pytest.approx(0.04)
        budget = program_budget(connection, program.id)
        assert budget.spent_index == (0,)
        assert budget.remaining_tests == 5
        assert budget.slices == pytest.approx((0.04, 0.02, 0.01, 0.01, 0.01, 0.01))
        assert budget.remaining_alpha == pytest.approx(0.06)
        # Slice order is fixed: the caller cannot pick a later, larger remaining slice.
        for expected_index in range(1, 6):
            entry = spend_test(connection, program.id, actor=owner)
            assert entry.test_index == expected_index
        with pytest.raises(AttemptLedgerRefused) as exhausted:
            spend_test(connection, program.id, actor=owner)
        assert exhausted.value.code == BUDGET_EXHAUSTED
        final = program_budget(connection, program.id)
        assert final.remaining_tests == 0
        assert final.remaining_alpha == pytest.approx(0.0)
        assert final.spent_index == (0, 1, 2, 3, 4, 5)
    finally:
        connection.close()


def test_spend_test_reads_receipts_only_through_the_verified_loader(monkeypatch):
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        seen: list[str] = []

        def fake_load(conn, campaign_id):
            seen.append(campaign_id)
            assert conn is connection
            return VerifiedReceipt(
                receipt={"campaign_id": campaign_id},
                digest="ab" * 32,
                created_at="2026-01-01T00:00:00Z",
            )

        monkeypatch.setattr("tessera_control.attempt_ledger.load_verified_receipt", fake_load)
        entry = spend_test(connection, program.id, actor=owner, campaign_id="camp_test")
        assert seen == ["camp_test"]
        assert entry.receipt_digest == "ab" * 32
        assert entry.campaign_id == "camp_test"

        def missing(conn, campaign_id):
            return None

        monkeypatch.setattr("tessera_control.attempt_ledger.load_verified_receipt", missing)
        with pytest.raises(AttemptLedgerRefused) as refused:
            spend_test(connection, program.id, actor=owner, campaign_id="camp_gone")
        assert refused.value.code == RECEIPT_MISSING
    finally:
        connection.close()


def test_deflated_sharpe_uses_the_program_attempt_count():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        experiment_id = _insert_experiment(connection, "dd", locks=1)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        spend_test(connection, program.id, actor=owner, experiment_id=experiment_id)
        assert n_trials(connection, program.id) == 2
        returns = [0.01, 0.02, -0.005, 0.015, 0.0, 0.01, 0.008, -0.002]
        result = deflated_sharpe_for_program(connection, program.id, returns)
        assert result.n_trials == 2
        with pytest.raises(ValueError, match="cannot be less"):
            deflated_sharpe_for_program(connection, program.id, returns, n_trials_override=1)
    finally:
        connection.close()


def test_enrollment_is_permanent_and_unknown_programs_are_not_found():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        experiment_id = _insert_experiment(connection, "ee", locks=1)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        with pytest.raises(Conflict, match="already enrolled"):
            enroll_experiment(connection, program.id, experiment_id, actor=owner)
        with pytest.raises(NotFound):
            enroll_experiment(connection, program.id, "rexp_" + "f" * 32, actor=owner)
        with pytest.raises(NotFound):
            n_trials(connection, "rprog_" + "0" * 32)
    finally:
        connection.close()


def test_sync_is_idempotent_when_locks_are_already_recorded():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        experiment_id = _insert_experiment(connection, "ff", locks=1)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        again = sync_experiment_locks(connection, program.id, actor=owner)
        assert again == []
        assert n_trials(connection, program.id) == 1
    finally:
        connection.close()


# -- lock hook (optional; no-op when the experiment is not enrolled) ----------------


@pytest.fixture
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def _content(**overrides):
    value = {
        "kind": "plan",
        "title": "Does the new ranking beat the baseline?",
        "question": "Does variant B raise the daily hit rate over baseline A?",
        "universe": "All eligible sessions in the evaluation pool.",
        "dates": {
            "start": "2026-12-01",
            "end": "2026-12-31",
            "test_dates": ["2026-12-01", "2026-12-02"],
            "look_dates": ["2026-12-15", "2026-12-31"],
        },
        "comparison": "B against A on the same days only.",
        "statistic": "Daily hit rate difference, B minus A.",
        "test": "One-sided paired t-test over days, alpha 0.05.",
        "mid_test_event_rules": "An outage longer than an hour voids the day for both arms.",
        "void_day_rules": "A void day is dropped from both arms; never imputed.",
        "evidence_class": "confirmatory",
        "what_a_pass_would_not_show": "That B helps outside this pool or period.",
        "metric_categories": ["calibration"],
    }
    value.update(overrides)
    return value


def test_experiment_lock_is_recorded_only_when_the_experiment_is_enrolled(tmp_path, _clean_modules):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    owner_header = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {owner_header[0]: owner_header[1], "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
    env.human()
    created = client.post(
        "/experiments",
        headers=owner | {"Idempotency-Key": "c1"},
        json={"content": _content()},
    )
    assert created.status_code == 201, created.text
    experiment = created.json()
    # A lock with no program leaves the ledger empty (defaults identical to today).
    locked = client.post(
        f"/experiments/versions/{experiment['version']['id']}/lock",
        headers=owner | {"Idempotency-Key": "l1"},
        json={"expected_content_digest": experiment["version"]["content_digest"]},
    )
    assert locked.status_code == 200, locked.text
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        count = connection.execute("SELECT COUNT(*) FROM research_attempt_entries").fetchone()[0]
        assert count == 0
        actor = _owner_actor(connection)
        program = create_program(connection, actor, name="alpha")
        enroll_experiment(connection, program.id, experiment["id"], actor=actor)
        assert n_trials(connection, program.id) == 1
        program_id = program.id
    finally:
        connection.close()
    # A later amendment lock is recorded automatically because the experiment is enrolled.
    changed = _content(title="A sharper question than before")
    proposed = client.post(
        f"/experiments/{experiment['id']}/versions",
        headers=human | {"Idempotency-Key": "a1"},
        json={"content": changed, "reason": "tighten the question after the first lock"},
    )
    assert proposed.status_code == 201, proposed.text
    version = proposed.json()
    locked_again = client.post(
        f"/experiments/versions/{version['id']}/lock",
        headers=owner | {"Idempotency-Key": "l2"},
        json={"expected_content_digest": version["content_digest"]},
    )
    assert locked_again.status_code == 200, locked_again.text
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        assert n_trials(connection, program_id) == 2
        kinds = [entry.kind for entry in list_entries(connection, program_id)]
        assert kinds.count("experiment_lock") == 2
        detail = client.get(f"/experiments/{experiment['id']}", headers=human).json()
        assert detail["attempts"] == 2
    finally:
        connection.close()


def test_create_attempt_ledger_schema_is_idempotent():
    connection = _memory()
    try:
        create_attempt_ledger_schema(connection)
        create_attempt_ledger_schema(connection)
    finally:
        connection.close()


def test_spend_and_attempts_require_an_owner_actor():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        with pytest.raises(Forbidden):
            spend_test(
                connection,
                program.id,
                actor={
                    "id": "x",
                    "role": "human",
                    "kind": "human_session",
                    "org_id": LOCAL_ORG_ID,
                },
            )
        with pytest.raises(TypeError):
            create_program(connection, name="beta")  # type: ignore[misc]
    finally:
        connection.close()


def test_confirmatory_tests_and_attempts_always_count():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        spent = spend_test(connection, program.id, actor=owner)
        assert spent.counts_toward_n is True
        counted = record_attempt(connection, program.id, kind="attempt", actor=owner)
        assert counted.counts_toward_n is True
        diagnostic = record_attempt(connection, program.id, kind="diagnostic", actor=owner)
        assert diagnostic.counts_toward_n is False
        assert n_trials(connection, program.id) == 2
    finally:
        connection.close()


def test_owner_exclusion_requires_a_reason_and_lowers_family_n():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        spent = spend_test(connection, program.id, actor=owner)
        assert n_trials(connection, program.id) == 1
        with pytest.raises(AttemptLedgerRefused) as missing:
            exclude_attempt(connection, program.id, actor=owner, reason="  ", entry_id=spent.id)
        assert missing.value.code == REASON_REQUIRED
        excluded = exclude_attempt(
            connection,
            program.id,
            actor=owner,
            reason="planted typo in the gate sheet",
            entry_id=spent.id,
        )
        assert excluded.kind == "exclusion"
        assert excluded.reason == "planted typo in the gate sheet"
        assert n_trials(connection, program.id) == 0
        with pytest.raises(AttemptLedgerRefused) as again:
            exclude_attempt(connection, program.id, actor=owner, reason="again", entry_id=spent.id)
        assert again.value.code == ALREADY_EXCLUDED
        with pytest.raises(AttemptLedgerRefused) as missing_entry:
            exclude_attempt(
                connection,
                program.id,
                actor=owner,
                reason="unknown",
                entry_id="rattempt_" + "0" * 32,
            )
        assert missing_entry.value.code == EXCLUSION_NOT_FOUND
    finally:
        connection.close()


def test_n_trials_covers_the_experiment_and_module_family():
    connection, owner = _owner_connection()
    try:
        experiment_id = _insert_experiment(connection, "11", locks=2)
        first = create_program(
            connection, owner, name="alpha", family="shared", module_id="mod.alpha"
        )
        enroll_experiment(connection, first.id, experiment_id, actor=owner)
        assert n_trials(connection, first.id) == 2
        # A new program that enrolls the same experiment does not reset N.
        second = create_program(connection, owner, name="beta")
        enroll_experiment(connection, second.id, experiment_id, actor=owner)
        spend_test(connection, second.id, actor=owner, experiment_id=experiment_id)
        assert set(family_program_ids(connection, first.id)) == {first.id, second.id}
        assert n_trials(connection, first.id) == 3
        assert n_trials(connection, second.id) == 3
        # A third program joins through the module id, without enrolling the experiment.
        third = create_program(connection, owner, name="gamma", module_id="mod.alpha")
        record_attempt(connection, third.id, kind="attempt", actor=owner)
        assert n_trials(connection, first.id) == 4
        assert n_trials(connection, third.id) == 4
    finally:
        connection.close()


def test_lock_dedupes_by_version_id_not_content_digest():
    connection, owner = _owner_connection()
    try:
        experiment_id = _insert_experiment(connection, "22", locks=1)
        program = create_program(connection, owner, name="alpha")
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        assert n_trials(connection, program.id) == 1
        # A later lock of identical content is still a distinct version.
        first = connection.execute(
            "SELECT id, content_digest FROM experiment_definition_versions WHERE experiment_id=?",
            (experiment_id,),
        ).fetchone()
        connection.execute(
            """INSERT INTO experiment_definition_versions (
                   id, experiment_id, version, status, content_json, content_digest,
                   proposal_digest, amends_version, reason, created_at, created_by,
                   created_org_id, decided_at, decided_by
               ) VALUES (?, ?, 2, 'locked', '{}', ?, ?, 1, 'lock again',
                         '2026-01-01T00:00:02Z', 'owner', ?, '2026-01-01T00:00:03Z', 'owner')""",
            (
                "rexver_" + "22".ljust(30, "0") + "02",
                experiment_id,
                first["content_digest"],
                first["content_digest"],
                LOCAL_ORG_ID,
            ),
        )
        written = sync_experiment_locks(connection, program.id, actor=owner)
        assert len(written) == 1
        assert written[0].payload["version_id"] != first["id"]
        assert written[0].content_digest == first["content_digest"]
        locks = [
            entry
            for entry in list_entries(connection, program.id)
            if entry.kind == "experiment_lock"
        ]
        assert len(locks) == 2
        assert n_trials(connection, program.id) == 2
    finally:
        connection.close()


def test_record_run_attempt_counts_matching_programs_and_requires_a_caller():
    connection, owner = _owner_connection()
    try:
        experiment_id = _insert_experiment(connection, "33", locks=0)
        enrolled = create_program(connection, owner, name="alpha", module_id="mod.run")
        enroll_experiment(connection, enrolled.id, experiment_id, actor=owner)
        named = create_program(connection, owner, name="beta", module_id="mod.run")
        outsider = create_program(connection, owner, name="gamma")
        written = record_run_attempt(
            connection, owner, module_id="mod.run", experiment_id=experiment_id, reason="live run"
        )
        assert {entry.program_id for entry in written} == {enrolled.id, named.id}
        assert all(entry.kind == "attempt" and entry.counts_toward_n for entry in written)
        assert n_trials(connection, enrolled.id) == 2
        assert n_trials(connection, outsider.id) == 0
        with pytest.raises(Forbidden):
            record_run_attempt(
                connection,
                {
                    "id": "intruder",
                    "role": "agent",
                    "kind": "agent",
                    "org_id": LOCAL_ORG_ID,
                    "credential_id": "nope",
                    "agent_destination": "planner.local",
                },
                module_id="mod.run",
            )
        agent = _seed_agent(connection, name="linker", actions=["experiments:propose"])
        more = record_run_attempt(connection, agent, module_id="mod.run")
        assert len(more) == 2
        assert n_trials(connection, enrolled.id) == 4
    finally:
        connection.close()


def test_an_absolute_result_dict_has_no_series_keys():
    from tessera_control.scoring_harness import CostModel, score_period_returns

    rows = [
        {
            "period": "d1",
            "gross_return": 0.02,
            "turnover": 0.5,
            "reference_return": 0.01,
            "reference_scale": 0.5,
        },
        {
            "period": "d2",
            "gross_return": -0.01,
            "turnover": 0.25,
            "reference_return": -0.02,
            "reference_scale": 1.5,
        },
        {
            "period": "d3",
            "gross_return": 0.03,
            "turnover": 0.0,
            "reference_return": 0.02,
            "reference_scale": 1.0,
        },
    ]
    cost = CostModel(bps_per_turn=10.0)
    absolute = score_result_as_dict(score_period_returns(rows, cost_model=cost, n_resamples=20))
    new_keys = {"series", "book_gross_returns", "reference_returns", "reference_scales"}
    assert not new_keys & set(absolute)
    adjusted = score_result_as_dict(
        score_period_returns(rows, cost_model=cost, n_resamples=20, series="reference_adjusted")
    )
    assert set(adjusted) - set(absolute) == new_keys
    assert adjusted["series"] == {
        "kind": "reference_adjusted",
        "mean_scale": 1.0,
        "min_scale": 0.5,
        "max_scale": 1.5,
    }
    assert adjusted["book_gross_returns"] == [0.02, -0.01, 0.03]
    assert adjusted["reference_returns"] == [0.01, -0.02, 0.02]
    assert adjusted["reference_scales"] == [0.5, 1.5, 1.0]
