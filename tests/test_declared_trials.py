"""``trial_count`` declarations: the configurations a run says it tried raise *N*, once.
Synthetic module and synthetic values only."""

from __future__ import annotations

import pytest
from test_attempt_ledger import _owner_connection
from test_cost_convention import GateBound
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    WINNING,
    _bind_outputs,
    _clean_modules,
    _connect,
    _post,
)

from tessera_control.attempt_ledger import (
    create_program,
    is_declared_trials,
    ledger_extra_attempts,
    list_entries,
    n_trials,
    record_attempt,
)
from tessera_control.score_terms import (
    DECLARATION_VERSION,
    ScoreTermsRefused,
    declared_extra_trials,
)

PLAN = {
    "name": "configs",
    "kind": "trial_count",
    "rule_id": "example-rule",
    "max_configurations": 12,
}
FOLDS = ("gate", *(f"fold{i:02d}" for i in range(1, 15)))
SWEEP, OTHER_SWEEP = "a" * 64, "b" * 64


def _tried(stage_key: str, tried: int = 12, digest: str = SWEEP, name: str = "configs") -> dict:
    return {
        "version": DECLARATION_VERSION,
        "kind": "trial_count",
        "name": name,
        "rule_id": "example-rule",
        "stage_key": stage_key,
        "configurations_tried": tried,
        "configurations_digest": digest,
    }


def _bound(tmp_path, monkeypatch, declared, *, plan=(PLAN,), **scoring) -> GateBound:
    bound = GateBound(tmp_path, monkeypatch, declarations=list(plan), **scoring)
    bound.gate_stage_keys = frozenset(item["stage_key"] for item in declared)
    _bind_outputs(bound, declared)
    return bound


def _ledger(bound, program=None) -> tuple[int, int, list]:
    """``(n_trials, ledger_extra_attempts, the declared-trials entries)`` of one program."""
    program = program or bound.program
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        entries = [e for e in list_entries(connection, program) if is_declared_trials(e)]
        return (
            n_trials(connection, program),
            ledger_extra_attempts(connection, program),
            entries,
        )
    finally:
        connection.close()


def test_twelve_configurations_over_fifteen_folds_add_eleven(tmp_path, monkeypatch):
    declared = [_tried(stage) for stage in FOLDS]
    assert len(declared) == 15
    bound = _bound(tmp_path, monkeypatch, declared)
    assert _ledger(bound)[:2] == (1, 1)
    computed = bound.score(WINNING, compute=True, declarations=declared)
    assert computed.status_code == 200, computed.text
    # The run itself and eleven more, not fifteen times eleven.
    assert computed.json()["n_trials"] == 12
    assert computed.json()["result"]["deflated"]["n_trials"] == 12
    # A compute adds nothing to the ledger.
    assert _ledger(bound) == (1, 1, [])


def test_a_record_counts_the_trials_once(tmp_path, monkeypatch):
    declared = [_tried(stage) for stage in FOLDS]
    bound = _bound(tmp_path, monkeypatch, declared)
    computed = bound.score(WINNING, compute=True, declarations=declared).json()
    pinned = {"declarations": declared, "expected_result_digest": computed["result_digest"]}
    recorded = bound.score(WINNING, key="r1", **pinned)
    assert recorded.status_code == 201, recorded.text
    trials, extra, entries = _ledger(bound)
    assert trials == extra == 12
    [entry] = entries
    assert entry.payload["trial_weight"] == 11 and entry.counts_toward_n
    assert (entry.campaign_id, entry.receipt_digest) == (bound.campaign, "d" * 64)
    # Now the ledger holds them, so the same score reads the same N: D is zero.
    again = bound.score(WINNING, compute=True, declarations=declared)
    assert again.status_code == 200, again.text
    assert again.json()["n_trials"] == 12
    assert again.json()["result_digest"] == computed["result_digest"]
    # A replayed key and a second record both leave one entry.
    replayed = bound.score(WINNING, key="r1", **pinned)
    assert replayed.json()["id"] == recorded.json()["id"]
    second = bound.score(WINNING, key="r2", **pinned)
    assert second.status_code == 201, second.text
    assert second.json()["id"] != recorded.json()["id"]
    assert _ledger(bound) == (12, 12, entries)


def test_a_sibling_program_does_not_count_the_trials_again(tmp_path, monkeypatch):
    declared = [_tried("gate")]
    bound = _bound(tmp_path, monkeypatch, declared)
    body = {"name": "beta", "module_id": "tessera.synthetic"}
    sibling = _post(bound.client, "/attempt-programs", body, bound.owner, "p2").json()["id"]
    bound.count_run()
    assert bound.score(WINNING, declarations=declared).status_code == 201
    assert _ledger(bound)[0] == _ledger(bound, sibling)[0] == 12
    bound.program = sibling
    computed = bound.score(WINNING, compute=True, declarations=declared)
    assert computed.json()["n_trials"] == 12


def test_distinct_configuration_lists_add_up(tmp_path, monkeypatch):
    # Two folds of one twelve-way sweep, and one of a five-way sweep: 1 + 11 + 4.
    declared = [_tried("gate"), _tried("fold01"), _tried("fold02", 5, OTHER_SWEEP)]
    bound = _bound(tmp_path, monkeypatch, declared)
    recorded = bound.score(WINNING, declarations=declared)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["n_trials"] == 16
    assert _ledger(bound)[:2] == (16, 16)


def test_the_name_is_part_of_the_pair():
    pairs = [("one", SWEEP, 12), ("one", SWEEP, 12), ("one", OTHER_SWEEP, 5), ("two", SWEEP, 3)]
    items = [
        {"name": name, "configurations_digest": digest, "configurations_tried": tried}
        for name, digest, tried in pairs
    ]
    assert declared_extra_trials(items) == 11 + 4 + 2
    # A row exclusion declares no trials; one configuration adds none.
    assert declared_extra_trials([{"name": "rows", "candidate_rows": 9}]) == 0
    assert declared_extra_trials([items[0] | {"configurations_tried": 1}]) == 0
    with pytest.raises(ScoreTermsRefused) as refused:
        declared_extra_trials([items[0], items[0] | {"configurations_tried": 11}])
    assert refused.value.code == "score_input_invalid"


def test_one_list_counted_two_ways_is_refused(tmp_path, monkeypatch):
    declared = [_tried("gate", 12), _tried("fold01", 11)]
    bound = _bound(tmp_path, monkeypatch, declared)
    for compute in (True, False):
        refused = bound.score(WINNING, compute=compute, declarations=declared)
        assert (refused.status_code, refused.json()["code"]) == (409, "score_input_invalid")
    assert _ledger(bound) == (1, 1, [])


def test_a_count_above_the_plans_maximum_is_refused(tmp_path, monkeypatch):
    declared = [_tried("gate", 13)]
    bound = _bound(tmp_path, monkeypatch, declared)
    refused = bound.score(WINNING, declarations=declared)
    assert (refused.status_code, refused.json()["code"]) == (
        409,
        "score_declaration_rule_mismatch",
    )
    assert "allows 12" in refused.json()["detail"]


def test_every_gate_stage_owes_its_count(tmp_path, monkeypatch):
    declared = [_tried("gate"), _tried("fold01")]
    bound = _bound(tmp_path, monkeypatch, declared)
    refused = bound.score(WINNING, declarations=declared[:1])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_missing")


@pytest.mark.parametrize(("declared_min", "expected"), [(10, 12), (50, 50)])
def test_the_plans_floor_is_not_added_to_the_count(tmp_path, monkeypatch, declared_min, expected):
    trials = {"basis": "ledger_or_declared_min", "declared_min": declared_min}
    declared = [_tried("gate")]
    bound = _bound(tmp_path, monkeypatch, declared, effective_trials=trials)
    computed = bound.score(WINNING, compute=True, declarations=declared)
    assert computed.status_code == 200, computed.text
    assert computed.json()["n_trials"] == expected


def test_the_request_model_keeps_the_two_kinds_apart(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch, [_tried("gate")])
    for change in ({"candidate_rows": 3}, {"configurations_tried": 0}, {"kind": "row_exclusion"}):
        refused = bound.score(WINNING, declarations=[_tried("gate") | change])
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")


def test_both_counts_honour_the_trial_weight():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        expected = 0
        # A weight that is not a positive integer reads as one, so it can never lower N.
        for weight, counted in ((None, 1), (5, 5), (0, 1), (-3, 1), (True, 1), ("7", 1), (2.0, 1)):
            payload = {} if weight is None else {"trial_weight": weight}
            entry = record_attempt(
                connection, program.id, kind="attempt", actor=owner, payload=payload
            )
            # An owner's entry never passes for the server's declared trials.
            assert not is_declared_trials(entry)
            expected += counted
            assert n_trials(connection, program.id) == expected
            assert ledger_extra_attempts(connection, program.id) == expected
        # An entry that does not count has no weight.
        record_attempt(
            connection, program.id, kind="diagnostic", actor=owner, payload={"trial_weight": 9}
        )
        assert n_trials(connection, program.id) == expected
        assert ledger_extra_attempts(connection, program.id) == expected
    finally:
        connection.close()
