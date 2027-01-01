"""Schema and release safety rails: an unbroken migration chain, convergence from recent
versions, versioned guardian and custody databases, and the plan-feature floor."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import conftest
import pytest
from test_deploy_upgrade import Fakes, make_plan, run
from test_schema_103_migration import undo_103
from test_schema_fingerprint import FRESH_SCHEMA_FINGERPRINTS, fingerprint

from tessera_control import deploy_upgrade, migrations
from tessera_control import plan_feature_floor as floors
from tessera_control.cli import main
from tessera_control.migrations import LATEST_SCHEMA_VERSION, MIGRATIONS, validate_migration_chain
from tessera_control.recovery import _table_shapes
from tessera_control.salad_custody import CUSTODY_SCHEMA_VERSION, CustodyBinding, SaladCustody
from tessera_control.salad_guardian import GUARDIAN_SCHEMA_VERSION, SaladGuardian
from tessera_control.store import DATABASE_NAME, initialize_state, migrate_state

# -- the migration chain ---------------------------------------------------------------------


def _import_source(tmp_path: Path, source: str, file_name: str) -> None:
    """Import ``source`` as a private copy of the migrations module. Each source has its own
    file: two of one size written in one second would share a cached ``.pyc``."""
    path = tmp_path / file_name
    path.write_text(source)
    name = "tessera_control._migrations_copy_for_test"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    try:
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("bridge", [None, "1"])
def test_a_version_raised_without_a_step_fails_at_import(tmp_path, monkeypatch, bridge):
    """The product check runs before any test shim can, so the bridge never masks the source."""
    monkeypatch.delenv(conftest.BRIDGE_ENV, raising=False)
    if bridge:
        monkeypatch.setenv(conftest.BRIDGE_ENV, bridge)
    source = Path(migrations.__file__).read_text()
    _import_source(tmp_path, source, "as_is.py")  # the source as it stands is contiguous
    literal = f"LATEST_SCHEMA_VERSION = {LATEST_SCHEMA_VERSION}\n"
    assert source.count("\n" + literal) == 1
    raised = source.replace(
        "\n" + literal, f"\nLATEST_SCHEMA_VERSION = {LATEST_SCHEMA_VERSION + 1}\n"
    )
    with pytest.raises(RuntimeError, match=rf"version\(s\) \[{LATEST_SCHEMA_VERSION}\]"):
        _import_source(tmp_path, raised, "raised.py")


def test_the_conftest_bridge_is_off_unless_the_variable_is_set(monkeypatch):
    monkeypatch.setattr(migrations, "MIGRATIONS", dict(MIGRATIONS))
    monkeypatch.setattr(migrations, "LATEST_SCHEMA_VERSION", LATEST_SCHEMA_VERSION + 1)
    for value in (None, "0", "true"):
        if value is None:
            monkeypatch.delenv(conftest.BRIDGE_ENV, raising=False)
        else:
            monkeypatch.setenv(conftest.BRIDGE_ENV, value)
        conftest._bridge_unlanded_migrations()
        with pytest.raises(RuntimeError, match="gap"):
            validate_migration_chain()
    monkeypatch.setenv(conftest.BRIDGE_ENV, "1")
    conftest._bridge_unlanded_migrations()
    validate_migration_chain()


def test_a_hole_or_a_step_past_the_latest_is_refused(monkeypatch):
    holed = {version: step for version, step in MIGRATIONS.items() if version != 57}
    monkeypatch.setattr(migrations, "MIGRATIONS", holed)
    with pytest.raises(RuntimeError, match=r"\[57\]"):
        validate_migration_chain()
    beyond = {**MIGRATIONS, LATEST_SCHEMA_VERSION: MIGRATIONS[1]}
    monkeypatch.setattr(migrations, "MIGRATIONS", beyond)
    with pytest.raises(RuntimeError, match="outside the chain"):
        validate_migration_chain()


# -- convergence from recent versions --------------------------------------------------------


def _drop(db: sqlite3.Connection, kind: str, pattern: str) -> None:
    names = [
        row[0]
        for row in db.execute("SELECT name FROM sqlite_schema WHERE type=? ORDER BY name", (kind,))
        if re.fullmatch(pattern, row[0])
    ]
    assert names, f"no {kind} matches {pattern}"
    for name in names:
        db.execute(f"DROP {kind} {name}")


# What each version added, as its removal: ``UNDO[n]`` takes a schema ``n`` database to ``n-1``.
# The recorded fingerprint of ``n-1`` proves each removal, so an old database here is the shape
# that version really had. A new schema version adds its entry (the test below fails without it).
UNDO = {
    94: [("index", "events_remote_execution_state_by_route_cursor")],
    95: [("table", "campaign_receipt_revisions")],
    96: [("trigger", "agent_clock_.*"), ("table", "agent_state_.*|agent_tool_previews")],
    97: [
        ("trigger", "agent_clock_campaign_salad_stages_.*"),
        ("table", "salad_settlement_evidence|salad_trueup_.*"),
    ],
    98: [("index", "events_salad_proxy_claim_by_nonce")],
    99: [
        (
            "table",
            "research_module_.*|experiment_definition.*|research_attempt_program.*"
            "|research_attempt_entries|research_attempt_enrollment_proposals|research_data_requests",
        )
    ],
    100: [("table", "storage_object_refs|storage_uploads|storage_licence_policies")],
    101: [("column", "campaign_holdout_claims.statistic_json")],
    102: [("table", "research_attempt_score_computes")],
    # 103 rebuilt the claims table, which no drop can undo.
    103: [("call", undo_103)],
    104: [
        (
            "table",
            "owner_inbox_state|owner_decision_requests|involvement_settings"
            "|delegated_data_decisions",
        ),
        ("index", "events_agent_reports_by_.*"),
    ],
    105: [
        ("table", "agent_memory_records"),
        ("table", "agent_memory_revisions"),
        ("table", "context_documents"),
        ("table", "context_index_cursors"),
    ],
    106: [
        (
            "table",
            "mcp_connectors|mcp_tool_snapshots|mcp_tool_policies|mcp_connections|mcp_grants"
            "|mcp_oauth_flows|mcp_call_approvals|mcp_call_ledger|mcp_run_taint",
        )
    ],
    107: [("table", "project_modules")],
}


def _downgrade(db: sqlite3.Connection, version: int) -> None:
    for current in range(LATEST_SCHEMA_VERSION, version, -1):
        for kind, pattern in UNDO[current]:
            if kind == "call":
                pattern(db)
            elif kind == "column":
                table, column = pattern.split(".")
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            else:
                _drop(db, kind, pattern)
    db.execute("UPDATE schema_meta SET schema_version=?", (version,))
    db.commit()


def _shape(db: sqlite3.Connection) -> dict:
    """Tables (columns, keys, indexes), triggers and every index's own definition."""
    tables, triggers, objects = _table_shapes(db)
    squash = re.compile(r"\s+")
    return {
        "tables": tables,
        "triggers": sorted((n, t, squash.sub(" ", sql)) for n, t, sql in triggers),
        "objects": objects,
        "indexes": sorted(
            (name, squash.sub(" ", sql or ""))
            for name, sql in db.execute("SELECT name, sql FROM sqlite_schema WHERE type='index'")
        ),
    }


@pytest.fixture(scope="module")
def fresh_state(tmp_path_factory) -> Path:
    state = tmp_path_factory.mktemp("fresh") / "state"
    initialize_state(state)
    return state


def _old_state(tmp_path: Path, version: int) -> Path:
    state = tmp_path / f"v{version}"
    initialize_state(state)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        _downgrade(db, version)
        assert fingerprint(db) == FRESH_SCHEMA_FINGERPRINTS[version]
        db.execute(
            "UPDATE operator_backup_health SET last_success_at='synthetic',last_backup_id='old'"
        )
        db.commit()
    return state


def test_every_recent_version_has_an_undo_entry():
    assert sorted(UNDO) == list(range(94, LATEST_SCHEMA_VERSION + 1))


@pytest.mark.parametrize("version", range(93, LATEST_SCHEMA_VERSION))
def test_a_recent_version_converges_on_the_fresh_schema(tmp_path, fresh_state, version):
    state = _old_state(tmp_path, version)
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    with (
        closing(sqlite3.connect(state / DATABASE_NAME)) as actual,
        closing(sqlite3.connect(fresh_state / DATABASE_NAME)) as expected,
    ):
        assert _shape(actual) == _shape(expected)
        assert actual.execute(
            "SELECT last_success_at,last_backup_id FROM operator_backup_health"
        ).fetchone() == (None, None)
        assert actual.execute("PRAGMA foreign_key_check").fetchall() == []


CLAIM = (
    "INSERT INTO campaign_holdout_claims (id,org_id,project_id,partition_digest,claim_scope,"
    "campaign_id,stage_key,input_name,approval_id,spec_digest,status,opened_at) "
    f"VALUES ('claim_1','o','p','{'a' * 64}','scope','c','final','labels','ap','d','opened','t')"
)


def test_100_to_101_to_102_adds_one_step_at_a_time_and_keeps_claims(tmp_path):
    state = _old_state(tmp_path, 100)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        db.execute(CLAIM)  # raw connection: foreign keys are off
        db.commit()
        before = db.execute("SELECT * FROM campaign_holdout_claims").fetchone()
        for version in (101, 102):
            MIGRATIONS[version - 1](db)
            db.commit()
            assert db.execute("SELECT schema_version FROM schema_meta").fetchone()[0] == version
            assert fingerprint(db) == FRESH_SCHEMA_FINGERPRINTS[version]
        assert db.execute("SELECT * FROM campaign_holdout_claims").fetchone() == (*before, None)


@pytest.mark.parametrize("held", [False, True])
def test_schema_96_marks_the_last_backup_stale_only_on_active_state(tmp_path, held):
    state = _old_state(tmp_path, 95)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        if held:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE control_recovery SET state='held'")
        MIGRATIONS[95](db)
        row = db.execute("SELECT last_backup_id FROM operator_backup_health").fetchone()
    assert row == (("old",) if held else (None,))


def test_a_fresh_database_is_stamped_from_the_constant(fresh_state):
    with closing(sqlite3.connect(fresh_state / DATABASE_NAME)) as db:
        assert db.execute("SELECT * FROM schema_meta").fetchall() == [(1, LATEST_SCHEMA_VERSION)]


# -- guardian and custody user_version -------------------------------------------------------

BINDING = CustodyBinding("tenant", "project", "op", 1, "artifact")


def _custody(root: Path) -> SaladCustody:
    return SaladCustody(root / "custody.db")


def _guardian(root: Path) -> SaladGuardian:
    return SaladGuardian(
        root / "guardian.db", custody=None, observe=lambda a: None, stop=lambda a: "pending"
    )


@pytest.fixture
def private(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    return root


def _dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return list(db.iterdump())


def _version(path: Path) -> int:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_an_unstamped_custody_store_is_upgraded_and_keeps_its_rows(private):
    path = private / "custody.db"
    store = _custody(private)
    store.register(BINDING, byte_cap=10, file_cap=1)
    # An older build's store: no stamp, and without the last additive columns.
    store.db.execute("ALTER TABLE files DROP COLUMN chunked")
    store.db.execute("ALTER TABLE inventories DROP COLUMN outputs")
    store.db.execute("PRAGMA user_version=0")
    store.db.close()
    for _ in range(2):  # idempotent
        store = _custody(private)
        assert store.db.execute("SELECT binding,byte_cap,file_cap FROM inventories").fetchall() == [
            (BINDING.key(), 10, 1)
        ]
        store.register(BINDING, byte_cap=10, file_cap=1)  # the row still matches
        store.db.close()
        assert _version(path) == CUSTODY_SCHEMA_VERSION == 1


def test_an_unstamped_guardian_database_is_upgraded_and_keeps_its_rows(private):
    path = private / "guardian.db"
    guardian = _guardian(private)
    guardian.db.execute(
        "INSERT INTO assignments(operation,assignment,status) VALUES('op','{}','stopped')"
    )
    guardian.db.execute("INSERT INTO events(operation,at,kind) VALUES('op',1.0,'armed')")
    guardian.db.commit()
    guardian.db.execute("ALTER TABLE assignments DROP COLUMN instance_seen_at")
    guardian.db.execute("PRAGMA user_version=0")
    guardian.close()
    for _ in range(2):
        guardian = _guardian(private)
        rows = guardian.db.execute(
            "SELECT operation,status,instance_seen_at FROM assignments"
        ).fetchall()
        assert rows == [("op", "stopped", None)]
        assert ("op", "armed") in guardian.db.execute(
            "SELECT operation,kind FROM events"
        ).fetchall()
        guardian.close()
        assert _version(path) == GUARDIAN_SCHEMA_VERSION == 1


@pytest.mark.parametrize("kind", ["custody", "guardian"])
def test_a_store_from_a_newer_release_is_refused_unchanged(private, kind):
    path = private / f"{kind}.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE future (x)")
        db.execute("INSERT INTO future VALUES (1)")
        db.execute("PRAGMA user_version=2")
        db.commit()
    path.chmod(0o600)
    before = _dump(path)
    opener = {"custody": _custody, "guardian": _guardian}[kind]
    for _ in range(2):  # the guardian's owner lock is given back on refusal
        with pytest.raises(ValueError, match=f"^{kind}_schema_from_newer_release$"):
            opener(private)
    assert _dump(path) == before and _version(path) == 2


# -- plan-feature floor ----------------------------------------------------------------------


def _below(state, target, **kwargs):
    with pytest.raises(floors.PlanFeatureFloorViolation) as refused:
        floors.check_rollback_feature_floor(state, target, **kwargs)
    assert refused.value.code == "rollback_below_plan_feature_floor"
    assert str(state) not in str(refused.value)
    return refused.value


def test_the_recorded_floor_only_rises_and_is_private(tmp_path):
    assert floors.check_rollback_feature_floor(tmp_path, 1).min_schema_version == 0
    floors.record_plan_feature_floor(
        tmp_path, min_schema_version=0, features=["attempt_score_computes"]
    )
    low = floors.record_plan_feature_floor(
        tmp_path, min_schema_version=90, features=["holdout_statistic_json"]
    )
    assert low == floors.read_plan_feature_floor(tmp_path)
    assert low == floors.FeatureFloor(102, ("attempt_score_computes", "holdout_statistic_json"))
    path = tmp_path / floors.FLOOR_FILE_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [floors.FLOOR_FILE_NAME]  # no leftovers
    _below(tmp_path, 101)
    _below(tmp_path, None)
    floors.check_rollback_feature_floor(tmp_path, 102)
    with pytest.raises(ValueError, match="unknown plan features"):
        floors.record_plan_feature_floor(tmp_path, min_schema_version=0, features=["typo"])


@pytest.mark.parametrize(
    "content", ["", "[]", '{"schema":"other"}', '{"schema":"tessera.plan-feature-floor.v1"}']
)
def test_an_unreadable_floor_file_fails_closed_and_is_never_overwritten(tmp_path, content):
    path = tmp_path / floors.FLOOR_FILE_NAME
    path.write_text(content)
    for call in (
        lambda: floors.check_rollback_feature_floor(tmp_path, LATEST_SCHEMA_VERSION),
        lambda: floors.record_plan_feature_floor(tmp_path, min_schema_version=1, features=[]),
    ):
        with pytest.raises(floors.PlanFeatureFloorViolation) as refused:
            call()
        assert refused.value.code == "plan_feature_floor_unreadable"
    assert path.read_text() == content


def _typed_claim(db):
    db.execute(CLAIM)
    db.execute("UPDATE campaign_holdout_claims SET statistic_json='{}'")


def _voided_claim(db):
    db.execute(CLAIM)
    db.execute("UPDATE campaign_holdout_claims SET status='voided', closed_at='t'")


def _released_claim(db):
    db.execute(CLAIM)
    db.execute("UPDATE campaign_holdout_claims SET released_at='t', released_attempt=1")


def _compute(db):
    db.execute("PRAGMA ignore_check_constraints=ON")
    columns = [
        (row[1], 1 if row[2] == "INTEGER" else "x")
        for row in db.execute("PRAGMA table_info(research_attempt_score_computes)")
    ]
    db.execute(
        f"INSERT INTO research_attempt_score_computes ({','.join(c for c, _ in columns)}) "
        f"VALUES ({','.join('?' for _ in columns)})",
        [value for _, value in columns],
    )


def _plan(extension, status="locked"):
    def insert(db):
        db.execute(
            "INSERT INTO experiment_definition_versions (id,experiment_id,version,status,"
            "content_json,content_digest,proposal_digest,created_at,created_by,created_org_id,"
            "decided_at) VALUES ('rexver_1','e',1,?,?,'d','d','t','p','o',?)",
            (
                status,
                json.dumps({"extensions": {"example": extension}}),
                None if status == "proposed" else "t",
            ),
        )

    return insert


CONNECTORS = {"sealed_holdout": {"connectors": ["example.rows"]}}
# Schema 103 plan terms: (feature, an extension that sets only that term).
TERMS_103 = [
    ("sealed_plan_cost", {"scoring": {"cost": {"quoted_bps": 5.0}}}),
    ("sealed_plan_stress", {"scoring": {"stress": [{"label": "s"}]}}),
    ("sealed_plan_capacity", {"scoring": {"capacity": {"adv_sessions": 20}}}),
    ("sealed_plan_min_dsr_probability", {"scoring": {"min_dsr_probability": 0.95}}),
    ("sealed_plan_effective_trials", {"scoring": {"effective_trials": {"basis": "ledger"}}}),
    ("sealed_plan_concentration", {"scoring": {"concentration": {"max_share": 0.5}}}),
    ("sealed_plan_trial_count", {"scoring": {"declarations": [{"kind": "trial_count"}]}}),
    ("sealed_plan_gate_card", {"sealed_holdout": {"gate_card": {"min_periods": 2}}}),
    ("sealed_plan_data_contract", {"data_contract": {"cut_mode": "vintages"}}),
    ("sealed_plan_error_budget_allocation", {"error_budget_allocation": {"total_alpha": 0.05}}),
]
UNSET_103 = {
    "scoring": {"cost": None, "declarations": [{"kind": "row_exclusion"}]},
    "sealed_holdout": {"gate_card": None},
    "data_contract": None,
}


@pytest.mark.parametrize(
    ("seed", "feature", "floor"),
    [
        (_typed_claim, "holdout_statistic_json", 101),
        (_compute, "attempt_score_computes", 102),
        (_plan({"sealed_holdout": {"statistic": {"metric": "m"}}}), "sealed_plan_statistic", 101),
        (_plan(CONNECTORS), "sealed_plan_connectors", 102),
        (_plan({"scoring": {"prerequisites": [{}]}}), "sealed_plan_prerequisites", 102),
        (_voided_claim, "holdout_claim_voided", 103),
        (_released_claim, "holdout_claim_released", 103),
        *((_plan(extension), feature, 103) for feature, extension in TERMS_103),
        (_plan(TERMS_103[0][1], "proposed"), None, 0),
        (_plan(UNSET_103), None, 0),
        (_plan(CONNECTORS, "proposed"), None, 0),
        (_plan({"sealed_holdout": {"connectors": None}}), None, 0),
        (lambda db: db.execute(CLAIM), None, 0),
    ],
)
def test_the_live_database_sets_a_floor_without_a_file(tmp_path, seed, feature, floor):
    state = tmp_path / "state"
    initialize_state(state)
    database = state / DATABASE_NAME
    with closing(sqlite3.connect(database)) as db:
        seed(db)
        db.commit()
    before = database.read_bytes()
    found = floors.inspect_database_feature_floor(database)
    assert found == floors.FeatureFloor(floor, (feature,) if feature else ())
    if floor:
        assert feature in _below(state, floor - 1, database_path=database).detail
    floors.check_rollback_feature_floor(state, max(floor, 1), database_path=database)
    assert database.read_bytes() == before
    assert not (state / floors.FLOOR_FILE_NAME).exists()


def test_an_older_or_missing_database_needs_no_floor_and_a_broken_one_refuses(tmp_path):
    state = _old_state(tmp_path, 98)
    assert floors.inspect_database_feature_floor(state / DATABASE_NAME).min_schema_version == 0
    assert floors.inspect_database_feature_floor(tmp_path / "none").min_schema_version == 0
    broken = tmp_path / "broken"
    broken.write_bytes(b"not a database" * 100)
    with pytest.raises(floors.PlanFeatureFloorViolation) as refused:
        floors.inspect_database_feature_floor(broken)
    assert refused.value.code == "plan_feature_floor_unreadable"


_KILLED_WRITER = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute(f"PRAGMA journal_mode={sys.argv[2]}")
if sys.argv[2] == "WAL":
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute(sys.argv[3])
db.execute("PRAGMA cache_size=1")  # spill, so the database file itself is left half-written
db.execute("BEGIN IMMEDIATE")
db.execute("DROP TABLE research_attempt_score_computes")
db.execute("CREATE TABLE half_done (x)")
for _ in range(500):
    db.execute("INSERT INTO half_done VALUES (?)", ("x" * 500,))
os._exit(9)
"""


def _kill_a_writer(database: Path, journal_mode: str = "DELETE", committed: str = "") -> None:
    """A real process that dies inside a transaction, after ``committed`` in WAL mode."""
    child = subprocess.run(
        [sys.executable, "-c", _KILLED_WRITER, str(database), journal_mode, committed],
        capture_output=True,
        timeout=60,
    )
    assert child.returncode == 9, child.stderr


def _sidecar(database: Path, suffix: str) -> Path:
    return database.with_name(database.name + suffix)


def _state_with_a_compute(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        _compute(db)
        db.commit()
    return state / DATABASE_NAME


def _refused_unreadable(database: Path) -> str:
    with pytest.raises(floors.PlanFeatureFloorViolation) as refused:
        floors.inspect_database_feature_floor(database)
    assert refused.value.code == "plan_feature_floor_unreadable"
    assert "move" not in refused.value.detail  # moving the database out would drop its floor
    return refused.value.detail


def test_a_hot_journal_is_recovered_and_the_committed_rows_still_count(tmp_path):
    database = _state_with_a_compute(tmp_path)
    before = _dump(database)
    _kill_a_writer(database)
    assert _sidecar(database, "-journal").stat().st_size > 0
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        with pytest.raises(sqlite3.OperationalError) as hot:  # the journal really is hot
            db.execute("SELECT 1 FROM sqlite_schema").fetchone()
    assert hot.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK
    found = floors.inspect_database_feature_floor(database)
    assert found == floors.FeatureFloor(102, ("attempt_score_computes",))
    assert _dump(database) == before  # exactly the last committed state


@pytest.mark.parametrize("keep_index", [True, False])
def test_rows_only_in_a_wal_left_by_a_crash_are_read_without_writing(tmp_path, keep_index):
    state = tmp_path / "state"
    initialize_state(state)
    database = state / DATABASE_NAME
    with closing(sqlite3.connect(database)) as db:
        db.execute(CLAIM)
        db.commit()
    _kill_a_writer(database, "WAL", "UPDATE campaign_holdout_claims SET statistic_json='{}'")
    if not keep_index:
        _sidecar(database, "-shm").unlink()
    wal = _sidecar(database, "-wal")
    before = database.read_bytes(), wal.read_bytes()
    assert before[1]
    found = floors.inspect_database_feature_floor(database)
    assert found == floors.FeatureFloor(101, ("holdout_statistic_json",))
    assert (database.read_bytes(), wal.read_bytes()) == before


def test_a_locked_database_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(floors, "_BUSY_SECONDS", 0.05)
    database = _state_with_a_compute(tmp_path)
    with closing(sqlite3.connect(database, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        assert "locked by another process" in _refused_unreadable(database)
        holder.execute("ROLLBACK")
    assert floors.inspect_database_feature_floor(database).min_schema_version == 102


def test_a_hot_journal_is_left_alone_when_recovery_cannot_run(tmp_path, monkeypatch):
    monkeypatch.setattr(floors, "_BUSY_SECONDS", 0.05)
    database = _state_with_a_compute(tmp_path)
    _kill_a_writer(database)
    journal = _sidecar(database, "-journal")
    before = database.read_bytes(), journal.read_bytes()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys\nf=open(sys.argv[1],'r+b')\n"
            "fcntl.lockf(f,fcntl.LOCK_EX,1,0x40000000)\nprint('held',flush=True)\n"
            "sys.stdin.read()",
            str(database),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout.readline() == b"held\n"
        assert "locked by another process" in _refused_unreadable(database)
    finally:
        holder.communicate()
    monkeypatch.setattr(floors, "_recover_hot_journal", lambda path: None)
    assert "interrupted transaction" in _refused_unreadable(database)
    assert (database.read_bytes(), journal.read_bytes()) == before


def test_a_corrupt_database_is_refused(tmp_path):
    database = _state_with_a_compute(tmp_path)
    content = bytearray(database.read_bytes())
    content[100:] = b"\xff" * (len(content) - 100)  # a valid header over damaged pages
    database.write_bytes(content)
    assert "cannot be read" in _refused_unreadable(database)
    assert database.read_bytes() == content


def _cli(monkeypatch, *arguments) -> int:
    monkeypatch.setattr("sys.argv", ["tessera", *map(str, arguments)])
    return main()


@pytest.mark.parametrize("source", ["file", "database"])
def test_deploy_rollback_refuses_below_the_floor_and_changes_nothing(
    tmp_path, monkeypatch, capsys, source
):
    plan, plan_path, state = make_plan(tmp_path, with_config=False)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        _downgrade(db, 101)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok"
    receipt = deploy_upgrade.write_receipt(plan, document)
    database = state / DATABASE_NAME
    if source == "file":
        floors.record_plan_feature_floor(
            state, min_schema_version=LATEST_SCHEMA_VERSION, features=[]
        )
    else:
        with closing(sqlite3.connect(database)) as db:
            _compute(db)
            db.commit()
    before = database.read_bytes()
    command = ("deploy-rollback", "--plan", plan_path, "--receipt", receipt)
    assert _cli(monkeypatch, *command) == 2
    captured = capsys.readouterr()
    assert "rollback_below_plan_feature_floor" in captured.err and captured.out == ""
    assert str(tmp_path) not in captured.err
    assert database.read_bytes() == before
    assert not list(state.glob("*rollback*"))
    assert not list((tmp_path / "receipts").glob("rollback-*"))


def test_deploy_rollback_above_the_floor_and_its_own_errors_are_unchanged(
    tmp_path, monkeypatch, capsys
):
    plan, plan_path, state = make_plan(tmp_path, with_config=False)
    receipt = deploy_upgrade.write_receipt(plan, run(plan, Fakes(), execute=True))
    floors.record_plan_feature_floor(state, min_schema_version=100, features=[])
    missing = tmp_path / "missing.json"
    assert _cli(monkeypatch, "deploy-rollback", "--plan", missing, "--receipt", receipt) == 2
    assert "Upgrade plan must be" in capsys.readouterr().err
    assert _cli(monkeypatch, "deploy-rollback", "--plan", plan_path, "--receipt", missing) == 2
    assert "the receipt cannot be read as JSON" in capsys.readouterr().err
    assert _cli(monkeypatch, "deploy-rollback", "--plan", plan_path, "--receipt", receipt) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "ok"
    # The rollback replaced the database, not the floor.
    assert floors.read_plan_feature_floor(state).min_schema_version == 100


@pytest.mark.parametrize("needs_floor", [False, True])
def test_deploy_rollback_after_a_killed_migration(tmp_path, monkeypatch, capsys, needs_floor):
    plan, plan_path, state = make_plan(tmp_path, with_config=False)
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        _downgrade(db, 101)
    receipt = deploy_upgrade.write_receipt(plan, run(plan, Fakes(), execute=True))
    database = state / DATABASE_NAME
    if needs_floor:
        with closing(sqlite3.connect(database)) as db:
            _compute(db)
            db.commit()
    _kill_a_writer(database)
    journal = _sidecar(database, "-journal")
    assert journal.exists()
    command = ("deploy-rollback", "--plan", plan_path, "--receipt", receipt)
    code = _cli(monkeypatch, *command)
    captured = capsys.readouterr()
    if needs_floor:  # the committed rows still bind
        assert code == 2 and "rollback_below_plan_feature_floor" in captured.err
        assert not list(state.glob("*rollback*"))
    else:
        assert code == 0, captured.err
        assert json.loads(captured.out)["result"] == "ok"
    assert not journal.exists()


@pytest.mark.parametrize("error", [PermissionError, AttributeError])
def test_an_unexpected_floor_check_error_stops_the_rollback_cleanly(
    tmp_path, monkeypatch, capsys, error
):
    def fail(*_):
        raise error(str(tmp_path))

    monkeypatch.setattr(floors, "check_deploy_rollback", fail)
    monkeypatch.setattr("tessera_control.deploy_upgrade_cli.run_rollback", pytest.fail)
    command = ("deploy-rollback", "--plan", tmp_path / "p", "--receipt", tmp_path / "r")
    assert _cli(monkeypatch, *command) == 1
    assert capsys.readouterr().err == f"deploy-rollback: floor check failed ({error.__name__})\n"


def test_migrate_records_the_floor_a_database_already_needs(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    initialize_state(state)
    assert _cli(monkeypatch, "migrate", "--state-dir", state) == 0
    assert not (state / floors.FLOOR_FILE_NAME).exists()
    with closing(sqlite3.connect(state / DATABASE_NAME)) as db:
        _compute(db)
        db.commit()
    assert _cli(monkeypatch, "migrate", "--state-dir", state) == 0
    assert floors.read_plan_feature_floor(state).features == ("attempt_score_computes",)
    (state / floors.FLOOR_FILE_NAME).write_text("broken")
    capsys.readouterr()
    assert _cli(monkeypatch, "migrate", "--state-dir", state) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == str(LATEST_SCHEMA_VERSION)
    assert "plan_feature_floor_unreadable" in captured.err
