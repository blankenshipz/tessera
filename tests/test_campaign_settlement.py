"""The single campaign settlement routine (ADR 0041 section 3 idempotency contract)."""

from __future__ import annotations

import ast
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from tessera_control import salad_trueup_schema as trueup_schema
from tessera_control.campaign_settlement import (
    BASES,
    SettlementRefused,
    TrueupRefused,
    apply_late_charge,
    apply_trueup_excess,
    confirm_settlement,
    record_evidence,
    release_to_trueup,
    settle_attempt,
)
from tessera_control.store import Conflict, NotFound, canonical_digest

NOW = "2026-01-01T00:00:00Z"
SRC = Path(__file__).resolve().parents[1] / "src" / "tessera_control"


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """CREATE TABLE campaigns (id TEXT PRIMARY KEY, held_cents INTEGER, settled_cents INTEGER);
        CREATE TABLE campaign_stage_attempts (id TEXT PRIMARY KEY, campaign_id TEXT,
        hold_cents INTEGER, settled_cents INTEGER, settlement_basis TEXT,
        settlement_request_digest TEXT, revision INTEGER, updated_at TEXT);
        INSERT INTO campaigns VALUES ('c1', 50, 0);
        INSERT INTO campaign_stage_attempts VALUES ('a1','c1',50,NULL,NULL,NULL,1,'t');"""
    )
    yield connection
    connection.close()


def _digest(cents, basis):
    return canonical_digest(["a1", cents, basis])


def _settle(connection, cents=30, basis="human_charge", digest=None, on_settled=None):
    return settle_attempt(
        connection,
        "a1",
        cents=cents,
        basis=basis,
        request_digest=digest or _digest(cents, basis),
        now=NOW,
        on_settled=on_settled,
    )


def _state(connection):
    attempt = dict(connection.execute("SELECT * FROM campaign_stage_attempts").fetchone())
    campaign = dict(connection.execute("SELECT * FROM campaigns").fetchone())
    return attempt, campaign


def test_settle_moves_the_hold_and_runs_the_hook_in_the_transaction(db):
    seen = []
    result = _settle(db, on_settled=lambda conn, aid, cents, stamp: seen.append((aid, cents)))
    attempt, campaign = _state(db)
    assert result["replayed"] is False and result["settled_cents"] == 30
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (30, "human_charge")
    assert attempt["settlement_request_digest"] == _digest(30, "human_charge")
    assert (campaign["held_cents"], campaign["settled_cents"]) == (0, 30)
    assert seen == [("a1", 30)]


def test_the_same_digest_returns_the_stored_settlement_and_writes_nothing(db):
    _settle(db)
    before = _state(db)
    hooks = []
    again = _settle(db, on_settled=lambda *a: hooks.append(a))
    assert again["replayed"] is True and again["settled_cents"] == 30
    assert _state(db) == before and hooks == []


def test_a_different_digest_conflicts_and_writes_nothing(db):
    _settle(db)
    before = _state(db)
    with pytest.raises(Conflict):
        _settle(db, cents=40)
    with pytest.raises(Conflict):
        _settle(db, digest="0" * 64)
    assert _state(db) == before


def test_zero_only_bases_refuse_a_nonzero_amount(db):
    for basis in ("local_zero", "unclaimed_zero"):
        with pytest.raises(SettlementRefused):
            _settle(db, cents=1, basis=basis)
    assert _state(db)[0]["settled_cents"] is None
    assert _settle(db, cents=0, basis="unclaimed_zero")["settled_cents"] == 0


def test_an_unknown_basis_is_refused_and_not_stored(db):
    assert "made_up" not in BASES
    with pytest.raises(SettlementRefused):
        _settle(db, basis="made_up")
    assert _state(db)[0]["settlement_basis"] is None


def test_a_missing_attempt_is_not_found(db):
    from tessera_control.store import NotFound

    with pytest.raises(NotFound):
        settle_attempt(db, "nope", cents=0, basis="unclaimed_zero", request_digest="d", now=NOW)


def test_a_late_charge_attaches_without_reopening(db):
    _settle(db, cents=50, basis="guardian_bounded_hold")
    digest = _state(db)[0]["settlement_request_digest"]
    apply_late_charge(db, "a1", delta_cents=20, charged_total=70, now=NOW)
    attempt, campaign = _state(db)
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (70, "human_charge")
    assert attempt["settlement_request_digest"] == digest  # never reopened
    assert (campaign["held_cents"], campaign["settled_cents"]) == (0, 70)
    # The original request still replays as itself and still moves no money.
    again = _settle(db, cents=50, basis="guardian_bounded_hold")
    assert again["replayed"] is True and _state(db) == (attempt, campaign)
    with pytest.raises(SettlementRefused):
        apply_late_charge(db, "a1", delta_cents=0, charged_total=70, now=NOW)


@pytest.mark.parametrize("basis", ["local_zero", "unclaimed_zero", "provider_absent_zero"])
def test_a_late_charge_on_a_zero_only_basis_is_recorded_and_relabelled(db, basis):
    """Real money is always recordable; the zero-only label it contradicts becomes
    ``human_charge`` in the same write, so the attempt is never again read as proven zero."""
    db.execute(
        """UPDATE campaign_stage_attempts SET settled_cents=0, settlement_basis=?,
        settlement_request_digest='d' WHERE id='a1'""",
        (basis,),
    )
    db.execute("UPDATE campaigns SET held_cents=0 WHERE id='c1'")
    apply_late_charge(db, "a1", delta_cents=13, charged_total=13, now=NOW)
    attempt, campaign = _state(db)
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (13, "human_charge")
    assert attempt["settlement_request_digest"] == "d"  # never reopened
    assert campaign["settled_cents"] == 13


def test_a_late_charge_keeps_a_final_non_zero_basis(db):
    _settle(db, cents=50, basis="provider_billed")
    apply_late_charge(db, "a1", delta_cents=5, charged_total=55, now=NOW)
    assert _state(db)[0]["settlement_basis"] == "provider_billed"


def test_a_late_charge_needs_a_settlement(db):
    with pytest.raises(Conflict):
        apply_late_charge(db, "a1", delta_cents=5, charged_total=5, now=NOW)


def test_confirm_relabels_only_a_bounded_hold(db):
    _settle(db, cents=50, basis="guardian_bounded_hold")
    assert confirm_settlement(db, "a1", charged_total=50, now=NOW) is True
    attempt, campaign = _state(db)
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (50, "human_charge")
    assert campaign["settled_cents"] == 50
    assert confirm_settlement(db, "a1", charged_total=50, now=NOW) is False


# -- single writer ---------------------------------------------------------------------

_MONEY = re.compile(r"\b(settled_cents|held_cents|settlement_basis)\b")
_UPDATE = re.compile(
    r"UPDATE\s+(campaigns|campaign_stage_attempts)\b(.*?)(?:WHERE|\"\"\"|\"\))", re.S
)
_KWARG = re.compile(r"\b(settled_cents|held_cents|settlement_basis)\s*=[^=]")

# Precisely what may remain outside the settlement module: the hold reservation, which
# adds a new attempt's hold before any settlement exists.
ALLOWED = {("campaign_runner.py", "campaigns", "held_cents")}


def test_only_the_settlement_module_moves_campaign_money():
    found = set()
    for path in sorted(SRC.glob("*.py")):
        if path.name == "campaign_settlement.py":
            continue
        text = path.read_text()
        for match in _UPDATE.finditer(text):
            for column in set(_MONEY.findall(match.group(2))):
                found.add((path.name, match.group(1), column))
        # No generic field write (``_set_attempt``/``_touch``) may carry a money column.
        if path.name.startswith("campaign_"):
            for call in re.finditer(r"_(?:set_attempt|touch)\((.*?)\)\n", text, re.S):
                assert not _KWARG.search(call.group(1)), (path.name, call.group(0)[:80])
    assert found == ALLOWED, found ^ ALLOWED


def _functions_with(pattern):
    """Names of the functions in the settlement module whose own source matches."""
    text = (SRC / "campaign_settlement.py").read_text()
    return {
        node.name
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.FunctionDef) and pattern.search(ast.get_source_segment(text, node))
    }


def test_inside_the_settlement_module_only_the_named_functions_move_money():
    text = (SRC / "campaign_settlement.py").read_text()
    writers = set()
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.FunctionDef):
            continue
        source = ast.get_source_segment(text, node)
        if any(_MONEY.search(match.group(2)) for match in _UPDATE.finditer(source)):
            writers.add(node.name)
    # The three writers that existed before, plus exactly the two true-up writers.
    # ``_release_one`` is the per-attempt body of ``release_to_trueup`` and has no other caller.
    assert writers == {
        "_settle_attempt",
        "apply_late_charge",
        "confirm_settlement",
        "_release_one",
        "apply_trueup_excess",
    }
    assert len(re.findall(r"\b_release_one\(", text)) == 2  # its definition and one call
    assert "_release_one(" in ast.get_source_segment(
        text,
        next(
            node
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.FunctionDef) and node.name == "release_to_trueup"
        ),
    )
    # Exactly one function may lower a settled amount, and it never sets a basis.
    lowering = re.compile(r"settled_cents\s*=\s*settled_cents\s*-")
    assert _functions_with(lowering) == {"_release_one"}
    assert _functions_with(re.compile(r"SET settled_cents=\?")) == {
        "_settle_attempt",
        "_release_one",
    }
    # ``record_evidence`` moves no money at all.
    assert "record_evidence" not in writers and "release_to_trueup" not in writers


def test_only_the_settlement_module_writes_evidence_and_release_rows():
    writes = re.compile(
        r"(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+"
        r"(\{[\w.]*(EVIDENCE_TABLE|RELEASES_TABLE)\}|salad_settlement_evidence\b|"
        r"salad_trueup_releases\b)"
    )
    found = {path.name for path in sorted(SRC.glob("*.py")) if writes.search(path.read_text())}
    assert found == {"campaign_settlement.py"}


# -- evidence-based settlement and true-up (schema 97) ------------------------------------

HOLD = 13
DIGEST = "ab" * 32
SCOPE = "scope_test"
LATER = "2026-02-01T00:00:00Z"


@pytest.fixture
def ledger():
    """Two finished campaigns of one organization and one of another, all settled at the
    full hold as bounded holds, in an open transaction."""
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """CREATE TABLE campaigns (id TEXT PRIMARY KEY, org_id TEXT, status TEXT,
        budget_cap_cents INTEGER, held_cents INTEGER, settled_cents INTEGER,
        revision INTEGER, updated_at TEXT, project_id TEXT, stop_reason TEXT);
        CREATE TABLE campaign_stage_attempts (id TEXT PRIMARY KEY, campaign_id TEXT,
        hold_cents INTEGER, settled_cents INTEGER, settlement_basis TEXT,
        settlement_request_digest TEXT, revision INTEGER, updated_at TEXT,
        stage_key TEXT, admitted_attempt_id TEXT);
        CREATE TABLE campaign_salad_attempts (attempt_id TEXT PRIMARY KEY,
        charged_cents INTEGER, settlement_confirmed_at TEXT, revision INTEGER,
        updated_at TEXT);
        -- What a release and an excess also read or write (review fixes of ADR 0325).
        CREATE TABLE campaign_stages (campaign_id TEXT, stage_key TEXT, experiment_id TEXT);
        CREATE TABLE experiment_budget_entries (experiment_id TEXT,
        admitted_attempt_id TEXT, category TEXT, amount_cents INTEGER);
        CREATE TABLE events (cursor INTEGER PRIMARY KEY, org_id TEXT, project_id TEXT,
        event_type TEXT, payload_json TEXT);
        CREATE TABLE execution_project_limits (project_id TEXT PRIMARY KEY,
        settled_cents INTEGER, updated_at TEXT);
        INSERT INTO execution_project_limits VALUES ('p1', 39, 't0');
        INSERT INTO campaigns VALUES ('c1','org_a','succeeded',100,26,0,1,'t0','p1',NULL);
        INSERT INTO campaigns VALUES ('c2','org_a','failed',100,13,0,1,'t0','p1',NULL);
        INSERT INTO campaigns VALUES ('c9','org_b','succeeded',100,13,0,1,'t0','p9',NULL);"""
    )
    trueup_schema.create_salad_trueup_schema(connection)
    for attempt_id, campaign_id in (("a1", "c1"), ("a2", "c1"), ("a3", "c2"), ("a9", "c9")):
        connection.execute(
            "INSERT INTO campaign_stage_attempts VALUES (?,?,?,NULL,NULL,NULL,1,'t0',?,?)",
            (attempt_id, campaign_id, HOLD, "s_" + attempt_id, "adm_" + attempt_id),
        )
        connection.execute(
            "INSERT INTO campaign_salad_attempts VALUES (?,NULL,NULL,1,'t0')", (attempt_id,)
        )
        settle_attempt(
            connection,
            attempt_id,
            cents=HOLD,
            basis="guardian_bounded_hold",
            request_digest=canonical_digest([attempt_id, HOLD]),
            now=NOW,
        )
    connection.execute(
        f"""INSERT INTO {trueup_schema.STATE_TABLE} (singleton, release_enabled_by,
        release_enabled_at, revision) VALUES (1, 'principal_owner', '{NOW}', 1)"""
    )
    connection.execute("BEGIN")
    yield connection
    connection.close()


def _evidence(connection, attempt_id, bound=3, refusal=None, digest=DIGEST, scope=SCOPE):
    return record_evidence(
        connection,
        attempt_id,
        bound_cents=bound,
        refusal_code=refusal,
        estimate_cents=Decimal("1.0"),
        rate_usd=Decimal("0.22"),
        uplift_percent=25,
        tail_seconds=120,
        stop_observed_at=NOW,
        billing_scope=scope,
        evidence_digest=digest,
        now=NOW,
    )


def _period(period_id="period_1", outcome="released", gross=12, target=16, org="org_a"):
    return {
        "period_id": period_id,
        "org_id": org,
        "billing_scope": SCOPE,
        "period_start": "2025-12-31T00:00:00Z",
        "period_end": "2026-01-02T00:00:00Z",
        "gross_usage_cents": gross,
        "target_cents": target,
        "outcome": outcome,
        "request_digest": "cd" * 32,
        "source_reference": "synthetic invoice 1",
        "evidence_digest": "ef" * 32,
        "actor": "principal_owner",
    }


def _alloc(**amounts):
    return [{"attempt_id": key, "released_to_cents": value} for key, value in amounts.items()]


def _dump(connection):
    return {
        table: [
            tuple(row)
            for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1")  # noqa: S608
        ]
        for table in (
            "campaigns",
            "campaign_stage_attempts",
            "campaign_salad_attempts",
            trueup_schema.EVIDENCE_TABLE,
            trueup_schema.PERIODS_TABLE,
            trueup_schema.RELEASES_TABLE,
            trueup_schema.STATE_TABLE,
        )
    }


def _attempt_row(connection, attempt_id):
    return dict(
        connection.execute(
            "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
        ).fetchone()
    )


def _campaign_row(connection, campaign_id):
    return dict(connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone())


def test_evidence_is_stored_once_and_moves_no_money(ledger):
    before = {name: _dump(ledger)[name] for name in ("campaigns", "campaign_stage_attempts")}
    stored = _evidence(ledger, "a1")
    assert stored == {
        "attempt_id": "a1",
        "hold_cents": HOLD,
        "bound_cents": 3,
        "refusal_code": None,
        "evidence_digest": DIGEST,
        "replayed": False,
    }
    row = dict(ledger.execute(f"SELECT * FROM {trueup_schema.EVIDENCE_TABLE}").fetchone())
    assert (row["org_id"], row["estimate_cents"], row["rate_usd"]) == ("org_a", "1.0", "0.22")
    assert _evidence(ledger, "a1")["replayed"] is True
    with pytest.raises(Conflict):
        _evidence(ledger, "a1", digest="12" * 32)
    assert ledger.execute(f"SELECT count(*) FROM {trueup_schema.EVIDENCE_TABLE}").fetchone()[0] == 1
    after = _dump(ledger)
    assert {name: after[name] for name in before} == before


def test_evidence_refusal_code_is_stored_without_a_bound(ledger):
    stored = _evidence(ledger, "a1", bound=None, refusal="stop_not_twice_confirmed")
    assert (stored["bound_cents"], stored["refusal_code"]) == (None, "stop_not_twice_confirmed")
    # An attempt with a refusal can never be released.
    with pytest.raises(TrueupRefused):
        release_to_trueup(ledger, _period(), _alloc(a1=5), LATER)


def test_evidence_refuses_bad_bounds_floats_and_other_settlements(ledger):
    for bound in (0, HOLD + 1, 3.0, True):
        with pytest.raises(TrueupRefused):
            _evidence(ledger, "a1", bound=bound)
    with pytest.raises(TrueupRefused):  # both or neither
        _evidence(ledger, "a1", bound=3, refusal="estimate_above_hold")
    with pytest.raises(TrueupRefused):
        _evidence(ledger, "a1", bound=None, refusal=None)
    with pytest.raises(TrueupRefused):  # a float estimate is never stored
        record_evidence(
            ledger,
            "a1",
            bound_cents=3,
            refusal_code=None,
            estimate_cents=1.0,
            rate_usd="0.22",
            uplift_percent=25,
            tail_seconds=120,
            stop_observed_at=NOW,
            billing_scope=SCOPE,
            evidence_digest=DIGEST,
            now=NOW,
        )
    apply_late_charge(ledger, "a2", delta_cents=1, charged_total=HOLD + 1, now=NOW)
    with pytest.raises(TrueupRefused):  # no longer a bounded hold at the hold
        _evidence(ledger, "a2")
    with pytest.raises(NotFound):
        _evidence(ledger, "nope")
    assert ledger.execute(f"SELECT count(*) FROM {trueup_schema.EVIDENCE_TABLE}").fetchone()[0] == 0


def test_evidence_rows_cannot_be_updated_or_deleted(ledger):
    _evidence(ledger, "a1")
    for statement in (
        f"UPDATE {trueup_schema.EVIDENCE_TABLE} SET bound_cents=1",
        f"DELETE FROM {trueup_schema.EVIDENCE_TABLE}",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            ledger.execute(statement)


def test_release_lowers_attempt_and_campaign_by_the_exact_difference(ledger):
    for attempt_id in ("a1", "a2", "a3"):
        _evidence(ledger, attempt_id)
    untouched = (_attempt_row(ledger, "a9"), _campaign_row(ledger, "c9"))
    events = []
    result = release_to_trueup(
        ledger,
        _period(),
        _alloc(a3=4, a1=5, a2=7),
        LATER,
        emit=lambda conn, campaign_id, kind, payload: events.append((campaign_id, kind, payload)),
    )
    assert (result["hold_cents"], result["counted_cents"], result["freed_cents"]) == (39, 16, 23)
    for attempt_id, amount in (("a1", 5), ("a2", 7), ("a3", 4)):
        attempt = _attempt_row(ledger, attempt_id)
        assert (attempt["settled_cents"], attempt["settlement_basis"]) == (
            amount,
            "guardian_bounded_hold",
        )
        assert attempt["hold_cents"] == HOLD and attempt["revision"] == 3
        assert attempt["settlement_request_digest"] == canonical_digest([attempt_id, HOLD])
    c1, c2 = _campaign_row(ledger, "c1"), _campaign_row(ledger, "c2")
    # 26 - (13-5) - (13-7) = 12 and 13 - (13-4) = 4; nothing else on the campaign moves.
    assert (c1["settled_cents"], c1["held_cents"], c1["updated_at"], c1["revision"]) == (
        12,
        0,
        "t0",
        1,
    )
    assert (c2["settled_cents"], c2["held_cents"], c2["updated_at"], c2["revision"]) == (
        4,
        0,
        "t0",
        1,
    )
    assert (_attempt_row(ledger, "a9"), _campaign_row(ledger, "c9")) == untouched
    releases = [
        tuple(row)
        for row in ledger.execute(
            f"""SELECT attempt_id, period_id, hold_cents, bound_cents, released_to_cents
            FROM {trueup_schema.RELEASES_TABLE} ORDER BY attempt_id"""
        )
    ]
    assert releases == [
        ("a1", "period_1", 13, 3, 5),
        ("a2", "period_1", 13, 3, 7),
        ("a3", "period_1", 13, 3, 4),
    ]
    assert [(event[0], event[1], event[2]["attempt_id"]) for event in events] == [
        ("c1", "campaign.settlement_trueup", "a1"),
        ("c1", "campaign.settlement_trueup", "a2"),
        ("c2", "campaign.settlement_trueup", "a3"),
    ]
    period = dict(ledger.execute(f"SELECT * FROM {trueup_schema.PERIODS_TABLE}").fetchone())
    assert (period["outcome"], period["gross_usage_cents"], period["target_cents"]) == (
        "released",
        12,
        16,
    )
    assert trueup_schema.latched(trueup_schema.read_state(ledger)) is False


def test_release_at_the_hold_writes_a_release_row_and_changes_no_ledger_row(ledger):
    _evidence(ledger, "a3")
    before = (_attempt_row(ledger, "a3"), _campaign_row(ledger, "c2"))
    result = release_to_trueup(ledger, _period(gross=50, target=56), _alloc(a3=HOLD), LATER)
    assert result["freed_cents"] == 0
    assert (_attempt_row(ledger, "a3"), _campaign_row(ledger, "c2")) == before
    assert ledger.execute(f"SELECT count(*) FROM {trueup_schema.RELEASES_TABLE}").fetchone()[0] == 1


@pytest.mark.parametrize(
    "spoil",
    [
        "late_charge",  # settled_cents != hold and the basis is now human_charge
        "confirmed",  # basis differs, amount still the hold
        "lowered_outside",  # settled_cents != hold with the basis intact
        "charged",  # a human charge was absorbed
        "confirmed_at",
        "no_salad_row",
        "running",  # campaign not finished
        "other_scope",
        "no_evidence",
    ],
)
def test_release_compare_and_swap_refuses_and_keeps_every_row(ledger, spoil):
    _evidence(ledger, "a1")
    _evidence(ledger, "a2", scope="scope_other" if spoil == "other_scope" else SCOPE)
    if spoil == "no_evidence":
        ledger.execute("DROP TRIGGER salad_settlement_evidence_no_delete")
        ledger.execute(f"DELETE FROM {trueup_schema.EVIDENCE_TABLE} WHERE attempt_id='a2'")
    elif spoil == "late_charge":
        apply_late_charge(ledger, "a2", delta_cents=2, charged_total=HOLD + 2, now=NOW)
    elif spoil == "confirmed":
        confirm_settlement(ledger, "a2", charged_total=HOLD, now=NOW)
    elif spoil == "lowered_outside":
        ledger.execute("UPDATE campaign_stage_attempts SET settled_cents=12 WHERE id='a2'")
    elif spoil == "charged":
        ledger.execute("UPDATE campaign_salad_attempts SET charged_cents=13 WHERE attempt_id='a2'")
    elif spoil == "confirmed_at":
        ledger.execute(
            "UPDATE campaign_salad_attempts SET settlement_confirmed_at='t' WHERE attempt_id='a2'"
        )
    elif spoil == "no_salad_row":
        ledger.execute("DELETE FROM campaign_salad_attempts WHERE attempt_id='a2'")
    elif spoil == "running":
        ledger.execute("UPDATE campaigns SET status='running' WHERE id='c1'")
    before = _dump(ledger)
    events = []
    # a1 sorts first and is valid, so it is written and must be undone with the period row.
    with pytest.raises((TrueupRefused, Conflict)):
        release_to_trueup(
            ledger, _period(), _alloc(a1=8, a2=8), LATER, emit=lambda *a: events.append(a)
        )
    assert _dump(ledger) == before and events == []
    assert ledger.in_transaction  # the caller's transaction is still open and usable


def test_release_refuses_amounts_outside_bound_and_hold_and_below_the_target(ledger):
    for attempt_id in ("a1", "a2"):
        _evidence(ledger, attempt_id)
    before = _dump(ledger)
    for allocations, period in (
        (_alloc(a1=2, a2=13), _period()),  # below the bound
        (_alloc(a1=14, a2=3), _period()),  # above the hold
        (_alloc(a1=7, a2=8), _period(target=16)),  # counts 15, less than the target 16
        (_alloc(a1=13, a2=12), _period(gross=40, target=45)),  # target above holds: no lowering
        (_alloc(a1=5.0, a2=11), _period()),  # a float amount
        (_alloc(a1=8, a2=8), _period(gross=20, target=19)),  # target below the billed total
        (_alloc(a1=8, a2=8), _period(outcome="excess")),
        ([*_alloc(a1=8), *_alloc(a1=8)], _period()),
    ):
        with pytest.raises((TrueupRefused, sqlite3.IntegrityError)):
            release_to_trueup(ledger, period, allocations, LATER)
        assert _dump(ledger) == before


def test_release_is_refused_for_another_organization(ledger):
    _evidence(ledger, "a9")
    before = _dump(ledger)
    with pytest.raises(NotFound):
        release_to_trueup(ledger, _period(), _alloc(a9=13), LATER)
    assert _dump(ledger) == before


def test_release_needs_enablement_an_open_transaction_and_a_clear_latch(ledger):
    _evidence(ledger, "a1")
    _evidence(ledger, "a3")
    ledger.execute(
        f"UPDATE {trueup_schema.STATE_TABLE} SET release_enabled_by=NULL, release_enabled_at=NULL"
    )
    before = _dump(ledger)
    with pytest.raises(TrueupRefused, match="enablement"):
        release_to_trueup(ledger, _period(), _alloc(a1=13), LATER)
    assert _dump(ledger) == before
    ledger.execute(
        f"UPDATE {trueup_schema.STATE_TABLE} SET release_enabled_by='p', release_enabled_at='{NOW}'"
    )
    # Billed above the bounds: the release happens and the latch is set with it.
    release_to_trueup(
        ledger, _period(outcome="released_mismatch", gross=9, target=11), _alloc(a1=11), LATER
    )
    state = trueup_schema.read_state(ledger)
    assert trueup_schema.latched(state) and state["latched_period_id"] == "period_1"
    assert state["release_enabled_at"] == NOW
    before = _dump(ledger)
    with pytest.raises(TrueupRefused, match="latch"):
        release_to_trueup(ledger, _period("period_2"), _alloc(a3=13), LATER)
    assert _dump(ledger) == before
    ledger.execute(
        f"UPDATE {trueup_schema.STATE_TABLE} SET acknowledged_by='p', acknowledged_at='t'"
    )
    assert release_to_trueup(ledger, _period("period_2"), _alloc(a3=13), LATER)["freed_cents"] == 0
    ledger.execute("COMMIT")
    with pytest.raises(TrueupRefused, match="transaction"):
        release_to_trueup(ledger, _period("period_3"), [], LATER)


def test_an_attempt_is_released_at_most_once(ledger):
    _evidence(ledger, "a1")
    release_to_trueup(ledger, _period(target=13), _alloc(a1=13), LATER)
    before = _dump(ledger)
    with pytest.raises((TrueupRefused, sqlite3.IntegrityError)):
        release_to_trueup(ledger, _period("period_2", target=12), _alloc(a1=12), LATER)
    with pytest.raises(sqlite3.IntegrityError):  # the same period cannot be recorded twice
        release_to_trueup(ledger, _period(target=12), [], LATER)
    assert _dump(ledger) == before


def test_release_rolls_back_the_whole_period_when_the_event_writer_fails(ledger):
    for attempt_id in ("a1", "a2", "a3"):
        _evidence(ledger, attempt_id)
    before = _dump(ledger)

    def emit(connection, campaign_id, kind, payload):
        if payload["attempt_id"] == "a3":
            raise RuntimeError("event store failed")

    with pytest.raises(RuntimeError):
        release_to_trueup(
            ledger,
            _period(outcome="released_mismatch"),
            _alloc(a1=6, a2=6, a3=6),
            LATER,
            emit=emit,
        )
    # Nothing is kept even if the caller then commits: no period, release, latch or lowering.
    ledger.execute("COMMIT")
    assert _dump(ledger) == before


def test_a_late_human_charge_after_a_release_adds_only_what_exceeds_the_released_amount(ledger):
    _evidence(ledger, "a3")
    release_to_trueup(ledger, _period(gross=3, target=5), _alloc(a3=5), LATER)
    # The late-charge path covers "the settled amount" (5) when no charge was absorbed.
    covered = _attempt_row(ledger, "a3")["settled_cents"]
    apply_late_charge(ledger, "a3", delta_cents=9 - covered, charged_total=9, now=LATER)
    attempt, campaign = _attempt_row(ledger, "a3"), _campaign_row(ledger, "c2")
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (9, "human_charge")
    assert campaign["settled_cents"] == 9


def test_excess_adds_like_a_late_charge_and_keeps_the_basis(ledger):
    events = []
    result = apply_trueup_excess(
        ledger, "a1", 4, LATER, emit=lambda conn, cid, kind, payload: events.append((cid, kind))
    )
    attempt, campaign = _attempt_row(ledger, "a1"), _campaign_row(ledger, "c1")
    assert result["settled_cents"] == HOLD + 4 and result["settlement_basis"] == (
        "guardian_bounded_hold"
    )
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (
        HOLD + 4,
        "guardian_bounded_hold",
    )
    assert attempt["settlement_request_digest"] == canonical_digest(["a1", HOLD])
    assert (attempt["revision"], attempt["updated_at"]) == (3, LATER)
    assert (campaign["settled_cents"], campaign["held_cents"], campaign["updated_at"]) == (
        30,
        0,
        "t0",
    )
    assert events == [("c1", "campaign.trueup_excess")]
    # Same money effect as a late charge of the same size on the sibling attempt.
    apply_late_charge(ledger, "a2", delta_cents=4, charged_total=HOLD + 4, now=LATER)
    assert _attempt_row(ledger, "a2")["settled_cents"] == attempt["settled_cents"]
    assert _campaign_row(ledger, "c1")["settled_cents"] == 34
    # An attempt above its hold is no longer releasable.
    _evidence_blocked = pytest.raises(TrueupRefused)
    with _evidence_blocked:
        _evidence(ledger, "a1")


def test_excess_refuses_non_positive_float_unsettled_and_zero_basis(ledger):
    ledger.execute(
        "INSERT INTO campaign_stage_attempts VALUES ('u1','c1',5,NULL,NULL,NULL,1,'t0',NULL,NULL)"
    )
    ledger.execute(
        "INSERT INTO campaign_stage_attempts VALUES "
        "('z1','c1',5,0,'unclaimed_zero',NULL,1,'t0',NULL,NULL)"
    )
    before = _dump(ledger)
    for delta in (0, -3, 2.0, True):
        with pytest.raises(TrueupRefused):
            apply_trueup_excess(ledger, "a1", delta, LATER)
    with pytest.raises(Conflict):
        apply_trueup_excess(ledger, "u1", 2, LATER)
    with pytest.raises(TrueupRefused):
        apply_trueup_excess(ledger, "z1", 2, LATER)
    with pytest.raises(NotFound):
        apply_trueup_excess(ledger, "nope", 2, LATER)
    assert _dump(ledger) == before


def _salad_revision(connection, attempt_id):
    return connection.execute(
        "SELECT revision FROM campaign_salad_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()[0]


def test_every_trueup_write_moves_the_revision_the_late_charge_pass_swaps_on(ledger):
    for attempt_id in ("a1", "a2", "a3"):
        _evidence(ledger, attempt_id)
    release_to_trueup(ledger, _period(), _alloc(a3=4, a1=5, a2=HOLD), LATER)
    # Lowered attempts move; one released at its hold counts what a late pass already read.
    assert [_salad_revision(ledger, a) for a in ("a1", "a2", "a3")] == [2, 1, 2]
    apply_trueup_excess(ledger, "a2", 4, LATER)
    assert _salad_revision(ledger, "a2") == 2


@pytest.mark.parametrize("cause", ["charge_entry", "reopened", "can_reopen"])
def test_release_refuses_a_recorded_charge_and_a_reopenable_campaign(ledger, cause):
    for attempt_id in ("a1", "a2", "a3"):
        _evidence(ledger, attempt_id)
    if cause == "charge_entry":
        # A charge recorded for the admitted attempt, not yet absorbed by any pass.
        ledger.execute("INSERT INTO campaign_stages VALUES ('c1', 's_a2', 'exp_1')")
        ledger.execute(
            "INSERT INTO experiment_budget_entries VALUES ('exp_1', 'adm_a2', 'compute', 12)"
        )
    elif cause == "reopened":
        ledger.execute(
            "INSERT INTO events (org_id, project_id, event_type, payload_json) VALUES "
            """('org_a', 'p1', 'campaign.remeasure_requested', '{"campaign_id": "c1"}')"""
        )
    else:
        ledger.execute(
            "UPDATE campaigns SET status='failed', "
            "stop_reason='stage_failed:s_a2:metrics_incomplete' WHERE id='c1'"
        )
    before = _dump(ledger)
    reason = "recorded compute charge" if cause == "charge_entry" else "re-measure"
    with pytest.raises(TrueupRefused, match=reason):
        release_to_trueup(ledger, _period(), _alloc(a3=4, a1=5, a2=7), LATER)
    assert _dump(ledger) == before
    # The campaign without the cause is still released on its own.
    result = release_to_trueup(ledger, _period(gross=1, target=4), _alloc(a3=4), LATER)
    assert result["freed_cents"] == HOLD - 4


def test_excess_is_added_to_the_project_spend_limit_ledger(ledger):
    apply_trueup_excess(ledger, "a1", 4, LATER)
    rows = ledger.execute("SELECT * FROM execution_project_limits").fetchall()
    assert [tuple(row) for row in rows] == [("p1", 43, LATER)]
    # A project with no limit row has no such ledger; the excess is still counted.
    apply_trueup_excess(ledger, "a9", 2, LATER)
    assert _attempt_row(ledger, "a9")["settled_cents"] == HOLD + 2
    assert ledger.execute("SELECT COUNT(*) FROM execution_project_limits").fetchone()[0] == 1
