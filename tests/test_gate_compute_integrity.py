"""What a gate score is computed from, and when. Scoring holds no write lock and refuses when
its inputs moved (P2-23); a run counts once over a module's programs (P2-24); an uncounted
completed run blocks its family's gate (P2-27); a diagnostic cannot show the gate number
(P2-22). Synthetic module and synthetic values only."""

from __future__ import annotations

import json
import sqlite3

import pytest
from synthetic_module_fixture import insert_locked_synthetic_plan
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    LOSING,
    WINNING,
    Bound,
    _clean_modules,
    _connect,
    _example_scoring,
    _post,
)
from test_trading_plan_format_v103 import BUDGET

from tessera_control import attempt_ledger, attempt_ledger_commands, scoring_harness
from tessera_control.attempt_ledger_alerts import REFUSED_EVENT
from tessera_control.score_terms import periods_digest
from tessera_control.store import LOCAL_ORG_ID, Store, canonical_digest

PLAN_COST = {"role": "diagnostic", "bps_per_turn": 5.0}


@pytest.fixture
def bound(tmp_path, monkeypatch) -> Bound:
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    return bound


def _refusal(response) -> tuple[int, str]:
    return response.status_code, response.json().get("code")


def _get(bound, tail: str, program=None) -> dict:
    path = f"/attempt-programs/{program or bound.program}/{tail}"
    response = bound.client.get(path, headers=bound.owner)
    assert response.status_code == 200, response.text
    return response.json()


def _trials(bound, program=None) -> int:
    return _get(bound, "budget", program)["n_trials"]


def _computes(bound) -> list[tuple[str, str | None]]:
    listed = _get(bound, "score-computes")["computes"]
    return [(row["outcome"], row["refusal_code"]) for row in listed]


def _program(bound, name: str = "beta", **changes) -> str:
    body = {"name": name, "module_id": "tessera.synthetic"} | changes
    body = {field: value for field, value in body.items() if value is not None}
    created = _post(bound.client, "/attempt-programs", body, bound.owner, f"p-{name}")
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _campaign(bound, *, pinned: bool = True) -> str:
    """Another campaign, pinned to the same module unless ``pinned`` is false."""
    scored, bound.campaign = bound.campaign, bound._campaign()
    try:
        if pinned:
            bound._pin_module()
        return bound.campaign
    finally:
        bound.campaign = scored


def _complete(bound, campaign_id: str) -> None:
    """What the runner's completion does for ``campaign_id``: count it on the ledger."""
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        assert attempt_ledger.record_campaign_run_attempts(connection, campaign_id)
        connection.commit()
    finally:
        connection.close()


# -- P2-23: scored with no lock held, refused when the inputs moved -----------------------------


def test_the_bootstrap_runs_with_no_write_lock_held(bound, monkeypatch):
    database = bound.env.state / "tessera.sqlite3"
    free: list[bool] = []
    real = scoring_harness.moving_block_bootstrap_interval

    def probed(*args, **kwargs):
        other = sqlite3.connect(database, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        finally:
            other.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(scoring_harness, "moving_block_bootstrap_interval", probed)
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text
    after_compute = len(free)
    recorded = bound.score(WINNING, expected_result_digest=computed.json()["result_digest"])
    assert recorded.status_code == 201, recorded.text
    assert len(free) > after_compute > 0 and all(free)


def _while_scoring(monkeypatch, action) -> None:
    """Run ``action`` once, in the middle of the next score."""
    real = attempt_ledger_commands.score_period_returns
    pending = [action]

    def scored(*args, **kwargs):
        if pending:
            pending.pop()()
        return real(*args, **kwargs)

    monkeypatch.setattr(attempt_ledger_commands, "score_period_returns", scored)


@pytest.mark.parametrize("compute", [True, False], ids=["compute", "record"])
@pytest.mark.parametrize("moved", ["ledger", "binding"])
def test_inputs_that_move_during_scoring_refuse_the_score(bound, monkeypatch, moved, compute):
    sibling = _campaign(bound)

    def move():
        if moved == "ledger":
            _complete(bound, sibling)  # another run of the module finishes: N moves
        else:
            bound.receipt_outputs = []  # the returns are no longer an output of the run

    _while_scoring(monkeypatch, move)
    refused = bound.score(WINNING, key="moved", compute=compute)
    assert _refusal(refused) == (409, "score_result_changed")
    assert _get(bound, "scores")["scores"] == []
    # A gate compute that resolved its plan is recorded as refused; a record writes nothing.
    assert _computes(bound) == ([("refused", "score_result_changed")] if compute else [])
    bound.receipt_outputs = [periods_digest(WINNING)]
    again = bound.score(WINNING, key="again", compute=compute)
    assert again.status_code in (200, 201), again.text
    assert again.json()["n_trials"] == (2 if moved == "ledger" else 1)


def test_a_write_that_changes_no_input_does_not_refuse_the_score(bound, monkeypatch):
    # An unrelated campaign is submitted while the score is computed.
    _while_scoring(monkeypatch, lambda: _campaign(bound, pinned=False))
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text


# -- P2-24: one run is one trial over the module's programs -------------------------------------


def _run_entry(bound, program: str) -> dict:
    entries = _get(bound, "attempts", program)["attempts"]
    [entry] = [e for e in entries if e["campaign_id"] == bound.campaign and e["kind"] == "attempt"]
    return entry


def _exclude(bound, program: str) -> None:
    body = {"entry_id": _run_entry(bound, program)["id"], "reason": "synthetic exclusion"}
    path = f"/attempt-programs/{program}/exclusions"
    excluded = _post(bound.client, path, body, bound.owner, "exclude")
    assert excluded.status_code == 201, excluded.text


def test_a_run_on_two_programs_of_a_module_counts_once(bound):
    first, second = bound.program, _program(bound)
    bound.count_run()
    copies = [_run_entry(bound, program) for program in (first, second)]
    assert copies[0]["id"] != copies[1]["id"]
    assert copies[0]["receipt_digest"] == copies[1]["receipt_digest"]
    assert [_trials(bound, program) for program in (first, second)] == [1, 1]
    assert bound.score(WINNING, compute=True).json()["n_trials"] == 1
    # Another run is another trial, again once.
    _complete(bound, _campaign(bound))
    assert [_trials(bound, program) for program in (first, second)] == [2, 2]


@pytest.mark.parametrize("copied_first", [True, False])
def test_excluding_a_run_on_one_program_excludes_its_copies(bound, copied_first):
    first = bound.program
    if copied_first:
        second = _program(bound)
        bound.count_run()
        _exclude(bound, first)
    else:
        _exclude(bound, first)
        second = _program(bound)
        bound.count_run()
    assert _run_entry(bound, second)  # the copy stays on the chain
    assert [_trials(bound, program) for program in (first, second)] == [0, 0]
    # So the run cannot be gate-scored through the sibling at a lower N.
    bound.program = second
    assert _refusal(bound.score(WINNING)) == (409, "campaign_not_in_program")


# -- P2-27: a completed run the ledger could not count blocks the family's gate -----------------


def _refuse_completion(bound, campaign_id: str) -> None:
    """The event the runner appends when the ledger refuses a completion."""
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        row = connection.execute(
            "SELECT project_id, revision FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
        Store._event(
            connection,
            {"id": bound.env.owner["id"], "org_id": LOCAL_ORG_ID},
            row["project_id"],
            None,
            REFUSED_EVENT,
            row["revision"],
            {"campaign_id": campaign_id, "code": "receipt_missing"},
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("action", "body", "trials"),
    [("acknowledge", {"note": "seen"}, 1), ("repair", None, 2)],
)
def test_an_open_completion_refusal_blocks_a_siblings_gate(bound, action, body, trials):
    sibling = _campaign(bound)
    assert bound.score(WINNING, compute=True).status_code == 200
    _refuse_completion(bound, sibling)
    for compute in (True, False):
        refused = bound.score(WINNING, key="blocked", compute=compute)
        assert _refusal(refused) == (409, "completion_refusal_open")
        assert sibling in refused.json()["detail"]
    # Every program of the module is blocked; a diagnostic is not gate evidence, so it is not.
    first, bound.program = bound.program, _program(bound)
    bound.count_run()
    assert _refusal(bound.score(WINNING, compute=True)) == (409, "completion_refusal_open")
    bound.program = first
    diagnostic = bound.score(LOSING, compute=True, role="diagnostic", bps_per_turn=0.0)
    assert diagnostic.status_code == 200, diagnostic.text
    path = f"/operator/attempt-ledger-refusals/{sibling}/{action}"
    closed = bound.client.post(path, headers=bound.owner | {"Idempotency-Key": "close"}, json=body)
    assert closed.status_code == 200, closed.text
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text
    # A repair counts the run; an acknowledgement leaves it uncounted, as the owner accepted.
    assert computed.json()["n_trials"] == trials
    assert bound.score(WINNING, key="recorded").status_code == 201


def _enrolled(bound, program: str) -> str:
    """A new locked experiment, enrolled in ``program``."""
    ref = insert_locked_synthetic_plan(bound.env.state / "tessera.sqlite3")
    experiment_id = ref.split("@", 1)[0]
    path = f"/attempt-programs/{program}/experiments"
    body = {"experiment_id": experiment_id}
    enrolled = _post(bound.client, path, body, bound.owner, f"enroll-{program}-{experiment_id}")
    assert enrolled.status_code == 201, enrolled.text
    return experiment_id


def _store_spec(bound, campaign_id: str, spec_json: str) -> None:
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        connection.execute("DROP TRIGGER IF EXISTS campaigns_spec_immutable")
        connection.execute("UPDATE campaigns SET spec_json=? WHERE id=?", (spec_json, campaign_id))
        connection.commit()
    finally:
        connection.close()


def _binding_campaign(bound, experiment_id: str | None, module_id: str | None = None) -> str:
    """A campaign outside the gate's module that binds ``experiment_id``."""
    campaign_id = _campaign(bound, pinned=False)
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
    finally:
        connection.close()
    spec = json.loads(row["spec_json"])
    if experiment_id is not None:
        binding = {"experiment_id": experiment_id, "content_digest": "a" * 64, "role": "plan"}
        spec["experiments"] = [binding]
    if module_id is not None:
        spec["module_id"] = module_id
    _store_spec(bound, campaign_id, json.dumps(spec, sort_keys=True))
    return campaign_id


def _assert_blocked(bound, campaign_id: str) -> None:
    for compute in (True, False):
        refused = bound.score(WINNING, key="blocked", compute=compute)
        assert _refusal(refused) == (409, "completion_refusal_open")
        assert campaign_id in refused.json()["detail"]


@pytest.mark.parametrize("module_id", [None, "tessera.other"], ids=["unpinned", "other_module"])
@pytest.mark.parametrize("enrolled_in", ["gate_program", "sibling"])
def test_a_refusal_of_a_run_bound_to_a_family_experiment_blocks(bound, enrolled_in, module_id):
    program = bound.program if enrolled_in == "gate_program" else _program(bound)
    refused_run = _binding_campaign(bound, _enrolled(bound, program), module_id)
    before = bound.score(WINNING, compute=True)
    assert before.status_code == 200, before.text
    _refuse_completion(bound, refused_run)
    _assert_blocked(bound, refused_run)
    diagnostic = bound.score(LOSING, compute=True, role="diagnostic", bps_per_turn=0.0)
    assert diagnostic.status_code == 200, diagnostic.text
    # The repair adds the missing trial to the family's N, which is why the gate had to wait.
    path = f"/operator/attempt-ledger-refusals/{refused_run}/repair"
    repaired = bound.client.post(path, headers=bound.owner | {"Idempotency-Key": "repair"})
    assert repaired.status_code == 200, repaired.text
    after = bound.score(WINNING, compute=True)
    assert after.status_code == 200, after.text
    assert after.json()["n_trials"] == before.json()["n_trials"] + 1


def test_a_refusal_in_a_siblings_other_module_blocks(bound):
    # The sibling is in the family by a shared experiment only; its own module is another one.
    sibling = _program(bound, module_id="tessera.other")
    experiment_id = _enrolled(bound, bound.program)
    path = f"/attempt-programs/{sibling}/experiments"
    shared = _post(bound.client, path, {"experiment_id": experiment_id}, bound.owner, "share")
    assert shared.status_code == 201, shared.text
    refused_run = _binding_campaign(bound, None, "tessera.other")
    _refuse_completion(bound, refused_run)
    _assert_blocked(bound, refused_run)


@pytest.mark.parametrize(
    "spec_json",
    [
        "not json",
        "[]",
        '{"module_id": 7}',
        '{"experiments": "rexp"}',
        '{"experiments": [{"role": "plan"}]}',
    ],
)
def test_a_refusal_whose_programs_are_unknown_blocks(bound, spec_json):
    refused_run = _campaign(bound, pinned=False)
    _store_spec(bound, refused_run, spec_json)
    _refuse_completion(bound, refused_run)
    _assert_blocked(bound, refused_run)


def test_a_refusal_outside_the_module_does_not_block(bound):
    # This campaign names no module and binds no experiment, so it counts on no program: it is
    # outside the family, not only outside the module.
    _refuse_completion(bound, _campaign(bound, pinned=False))
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text


def test_a_refusal_in_an_unrelated_program_blocks_only_once_it_joins_the_family(bound):
    unrelated = _program(bound, module_id=None)
    experiment_id = _enrolled(bound, unrelated)
    refused_run = _binding_campaign(bound, experiment_id)
    _refuse_completion(bound, refused_run)
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text
    path = f"/attempt-programs/{bound.program}/experiments"
    joined = _post(bound.client, path, {"experiment_id": experiment_id}, bound.owner, "join")
    assert joined.status_code == 201, joined.text
    _assert_blocked(bound, refused_run)


@pytest.mark.parametrize("pinned", [True, False], ids=["same_module", "bound_experiment"])
def test_a_refusal_during_scoring_refuses_the_record(bound, monkeypatch, pinned):
    if pinned:
        sibling = _campaign(bound)
    else:
        sibling = _binding_campaign(bound, _enrolled(bound, bound.program))
    _while_scoring(monkeypatch, lambda: _refuse_completion(bound, sibling))
    refused = bound.score(WINNING)
    assert _refusal(refused) == (409, "score_result_changed")
    assert "completion_refusal_open" in refused.json()["detail"]


# -- P2-22: a diagnostic that would show the gate number ----------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {},
        # None of these changes the scored net returns, so it is the same look.
        {"seed": 7, "n_resamples": 40},
        {"kill_threshold": -1.0, "periods_per_year": 12},
        {"label": "renamed"},
        # Another cost shows a number from which the gate's follows, however small the change.
        {"bps_per_turn": 5.000005},
        {"bps_per_turn": 4.999995},
        {"bps_per_turn": 0.0},
        {"bps_per_turn": 10.0, "label": "high_cost"},
    ],
)
def test_an_unplanned_diagnostic_of_the_gate_output_is_refused(bound, change):
    for compute in (True, False):
        refused = bound.score(WINNING, key="d", compute=compute, **(PLAN_COST | change))
        assert _refusal(refused) == (409, "diagnostic_matches_gate_output")
        assert "'gate'" in refused.json()["detail"]
    assert _get(bound, "scores")["scores"] == [] and _computes(bound) == []


@pytest.mark.parametrize("case", ["another_stages_periods", "unbound_periods"])
def test_any_other_diagnostic_scores_and_adds_no_ledger_entry(bound, case):
    before = _get(bound, "attempts")["attempts"]
    if case == "another_stages_periods":
        bound.other_stages = [{"stage_key": "nulls", "outputs": [periods_digest(LOSING)]}]
    computed = bound.score(LOSING, compute=True, **PLAN_COST)
    assert computed.status_code == 200, computed.text
    recorded = bound.score(LOSING, **PLAN_COST)
    assert recorded.status_code == 201, recorded.text
    source_bound = recorded.json()["result"]["diagnostic"]["source_bound"]
    assert source_bound is (case != "unbound_periods")
    assert _get(bound, "attempts")["attempts"] == before
    assert _trials(bound) == 1 and _computes(bound) == []


def _list_gate_output(bound, monkeypatch) -> None:
    """Store the gate output's own row, so it is found without the request naming the run."""
    # The stored synthetic spec is patched in place and does not re-parse, which the holdout
    # lookup refuses first; it is not under test here.
    monkeypatch.setattr(
        attempt_ledger_commands, "plan_sealed_holdout_output", lambda *_args, **_kwargs: None
    )
    bound.env.execute(
        """INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key,
        direction, name, kind, sha256, size_bytes, data_class, created_at)
        VALUES ('io_returns','org_local',?,?,'s1','output','returns','other',?,10,
        'private_derived','2026-01-01T00:00:00Z')""",
        bound.env.project["id"],
        bound.campaign,
        periods_digest(WINNING),
    )


def _score_without_campaign(bound, periods, *, compute: bool, **terms):
    path = f"/attempt-programs/{bound.program}/scores" + ("/compute" if compute else "")
    return _post(bound.client, path, {"periods": periods, **terms}, bound.proposer, "loose")


def test_leaving_out_the_campaign_does_not_hide_the_gate_output(bound, monkeypatch):
    _list_gate_output(bound, monkeypatch)
    for cost in (5.0, 5.000005, 0.0):
        terms = PLAN_COST | {"bps_per_turn": cost}
        refused = _score_without_campaign(bound, WINNING, compute=True, **terms)
        assert _refusal(refused) == (409, "diagnostic_matches_gate_output")
    other = _score_without_campaign(bound, LOSING, compute=True, **PLAN_COST)
    assert other.status_code == 200, other.text


@pytest.mark.parametrize(
    ("module_id", "named"),
    [(None, True), (None, False), ("tessera.other", False)],
    ids=["no_module", "no_module_campaign_left_out", "other_module_campaign_left_out"],
)
def test_another_programs_diagnostic_of_the_gate_output_is_refused(
    bound, monkeypatch, module_id, named
):
    _list_gate_output(bound, monkeypatch)
    bound.program = _program(bound, module_id=module_id)
    for cost in (5.0, 5.000005):
        terms = PLAN_COST | {"bps_per_turn": cost}
        for compute in (True, False):
            if named:
                refused = bound.score(WINNING, key="d", compute=compute, **terms)
            else:
                refused = _score_without_campaign(bound, WINNING, compute=compute, **terms)
            assert _refusal(refused) == (409, "diagnostic_matches_gate_output")
    assert _get(bound, "scores")["scores"] == []
    # The program itself takes diagnostics: only the gate stage's output is refused.
    other = _score_without_campaign(bound, LOSING, compute=True, **PLAN_COST)
    assert other.status_code == 200, other.text


def _set_unenforced_plan(bound, **changes) -> None:
    """Point the module at a locked plan with a term core does not enforce. The synthetic
    module's own plan model has no such terms and would refuse the enable, so the stored state
    is changed instead; every reader and ``plan_enforcement`` stay the real ones."""
    database = bound.env.state / "tessera.sqlite3"
    config = {"experiment_ref": insert_locked_synthetic_plan(database, **changes)}
    bound.env.execute(
        """UPDATE research_module_state SET config_json=?, config_digest=?, revision=revision+1
        WHERE module_id='tessera.synthetic'""",
        json.dumps(config, sort_keys=True),
        canonical_digest(config),
    )


@pytest.mark.parametrize(
    ("term", "code"),
    [
        ("min_dsr_probability", "scoring_terms_not_enforced"),
        ("error_budget_allocation", "plan_terms_not_enforced"),
    ],
)
def test_a_diagnostic_of_a_run_under_unenforced_plan_terms_is_refused(
    bound, monkeypatch, term, code
):
    """The plan's gate terms cannot be read, so whether the diagnostic shows the gate number
    cannot be told: it is refused with the enforcement code, never scored."""
    _list_gate_output(bound, monkeypatch)
    if term == "min_dsr_probability":
        _set_unenforced_plan(bound, scoring=_example_scoring() | {term: 0.95})
    else:
        _set_unenforced_plan(bound, error_budget_allocation=BUDGET)
    for cost in (5.0, 0.0):
        terms = PLAN_COST | {"bps_per_turn": cost}
        for compute in (True, False):
            named = bound.score(WINNING, key="d", compute=compute, **terms)
            assert _refusal(named) == (409, code)
            loose = _score_without_campaign(bound, WINNING, compute=compute, **terms)
            assert _refusal(loose) == (409, code)
    assert _get(bound, "scores")["scores"] == [] and _computes(bound) == []
