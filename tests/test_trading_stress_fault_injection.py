"""Injected faults, and the rule that a guard or kill switch that stays silent has failed."""

from __future__ import annotations

import random
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-stress" / "src")
)

from tessera_trading_stress import (  # noqa: E402
    Engine,
    GuardVerdict,
    MissingPrices,
    RunawayTrading,
    StaleData,
    StressRefused,
    Tape,
    canonical_bytes,
    fault_from_mapping,
    make_tape,
    resample_blocks,
    run_fault,
    run_tape,
)

NAMES = ("A", "B", "C", "D")
FAULTS = [StaleData(seed=3), MissingPrices(seed=3), RunawayTrading(seed=3)]


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(StressRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _tape(count: int = 40) -> Tape:
    rng = random.Random(2)
    day, days = date(2019, 1, 2), []
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return make_tape((d, {name: rng.gauss(0.0, 0.01) for name in NAMES}) for d in days)


def _policy(context):
    return dict.fromkeys(NAMES, 0.25)


def _guard(context) -> GuardVerdict:
    reasons = []
    if context.as_of < context.session:
        reasons.append("stale_data")
    if any(value is None for value in context.values.values()):
        reasons.append("missing_prices")
    if not context.opening and context.turnover > 0.5:
        reasons.append("max_turnover")
    return GuardVerdict(bool(reasons), tuple(reasons))


def _switch(context) -> bool:
    return bool(context.guard_reasons)


def _silent(context) -> GuardVerdict:
    return GuardVerdict(False)


# -- injectors ----------------------------------------------------------------------------


def test_stale_data_repeats_the_last_good_session_and_its_date():
    tape = _tape()
    start = tape.sessions[10]
    injected = StaleData(sessions=3, start=start).inject(tape)
    assert injected.sessions == tape.sessions[10:13]
    for index, row in enumerate(injected.tape.rows):
        if 10 <= index < 13:
            assert row.values == tape.rows[9].values
            assert (row.session, row.as_of) == (tape.sessions[index], tape.sessions[9])
        else:
            assert row == tape.rows[index]
    assert [change["session"] for change in injected.changes] == list(injected.sessions)


def test_missing_prices_drops_exactly_what_it_records():
    tape = _tape()
    injected = MissingPrices(seed=5, sessions=4, name_share=0.5).inject(tape)
    dropped = {change["session"]: change["dropped"] for change in injected.changes}
    assert len(dropped) == 4
    for before, after in zip(tape.rows, injected.tape.rows, strict=True):
        gone = [name for name in NAMES if after.values[name] is None]
        assert gone == dropped.get(before.session, [])
        assert len(gone) in (0, 2)
        assert all(after.values[n] == before.values[n] for n in NAMES if n not in gone)


def test_the_missing_share_is_exact():
    names = [f"N{i:03}" for i in range(100)]
    days = _tape(4).sessions
    tape = make_tape((day, dict.fromkeys(names, 0.0)) for day in days)
    injected = MissingPrices(sessions=2, name_share=0.07).inject(tape)
    assert [len(change["dropped"]) for change in injected.changes] == [7, 7]


def test_missing_prices_can_name_the_names():
    tape = _tape()
    injected = MissingPrices(names=("B",)).inject(tape)
    assert all(change["dropped"] == ["B"] for change in injected.changes)
    assert _code(MissingPrices(names=("Z",)).inject, tape) == "fault_changes_nothing"


def test_runaway_trading_distorts_the_proposal_only_while_live():
    tape = _tape()
    injected = RunawayTrading(sessions=2, start=tape.sessions[5]).inject(tape)
    assert [row.values for row in injected.tape.rows] == [row.values for row in tape.rows]
    held, wanted = {"A": 1.0}, {"A": 0.9, "B": 0.1}
    assert injected.proposal(tape.sessions[4], held, wanted) == wanted
    assert injected.proposal(tape.sessions[5], held, wanted) == {}
    assert injected.proposal(tape.sessions[6], {}, wanted) == wanted
    scaled = RunawayTrading(mode="scale", multiplier=10.0).distort(held, wanted)
    assert scaled == {"A": pytest.approx(0.0), "B": pytest.approx(1.0)}


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: fault.kind)
def test_an_injected_fault_is_synthetic_seeded_and_never_first(fault):
    tape = _tape()
    first, again = fault.inject(tape), fault.inject(tape)
    assert first.label == first.tape.label == "synthetic"
    assert canonical_bytes(first.as_dict()) == canonical_bytes(again.as_dict())
    places = {type(fault)(seed=seed).inject(tape).sessions for seed in range(20)}
    assert len(places) > 1
    assert all(tape.sessions[0] not in place for place in places)


def test_bad_faults_are_refused():
    tape = _tape()
    assert _code(StaleData(sessions=40).inject, tape) == "tape_too_short"
    assert _code(StaleData(start=tape.sessions[0]).inject, tape) == "fault_start_invalid"
    assert _code(StaleData(start="2020-06-01").inject, tape) == "fault_start_invalid"
    assert _code(StaleData, start="2023-01-03") == "holdout_sealed"
    assert _code(RunawayTrading, multiplier=1.0) == "number_invalid"
    for names in (5, True, "A", [], {"A": 1}):
        fault = {"kind": "missing_prices", "names": names}
        assert _code(fault_from_mapping, fault) == "fault_invalid"
    assert _code(fault_from_mapping, {"kind": "earthquake"}) == "fault_kind_unknown"
    assert _code(fault_from_mapping, {"kind": "stale_data", "names": ["A"]}) == "object_invalid"
    made = fault_from_mapping({"kind": "missing_prices", "names": ["B"]}, seed=9)
    assert made == MissingPrices(seed=9, names=("B",))


# -- guards that fire ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "reason"),
    list(zip(FAULTS, ("stale_data", "missing_prices", "max_turnover"), strict=True)),
    ids=lambda value: getattr(value, "kind", value),
)
def test_a_guard_and_kill_switch_that_fire_pass(fault, reason):
    engine = Engine(_policy, _guard, _switch)
    result = run_fault(fault, _tape(), engine)
    assert (result.outcome, result.reasons) == ("passed", ())
    assert result.label == "synthetic"
    assert result.gate_verdict is False
    assert result.detail["guard"]["reasons"] == [reason]
    assert result.detail["guard"]["sessions_to_fire"] == 1
    assert result.detail["kill_switch"]["fired"] is True
    again = run_fault(fault, _tape(), engine)
    assert canonical_bytes(result.as_dict()) == canonical_bytes(again.as_dict())


def test_a_verdict_may_be_a_plain_mapping():
    def guard(context):
        verdict = _guard(context)
        return {"fired": verdict.fired, "reasons": list(verdict.reasons)}

    assert run_fault(StaleData(), _tape(), Engine(_policy, guard, _switch)).outcome == "passed"


def test_a_faulted_resampled_tape_is_synthetic():
    drawn = resample_blocks(_tape(), seed=1).tape
    result = run_fault(StaleData(), drawn, Engine(_policy, _guard, _switch))
    assert (result.outcome, result.label) == ("passed", "synthetic")


def test_runaway_turnover_is_recorded():
    result = run_fault(RunawayTrading(sessions=2), _tape(), Engine(_policy, _guard, _switch))
    rows = result.detail["runaway_turnover"]
    assert len(rows) == 2
    # The guard blocks the first sale, so the second session tries to sell the whole book again.
    assert all(row["runaway_turnover"] == pytest.approx(1.0) for row in rows)
    assert all(row["policy_turnover"] < 0.1 for row in rows)


# -- guards that do not -------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: fault.kind)
def test_silence_is_a_failure(fault):
    result = run_fault(fault, _tape(), Engine(_policy, _silent, _switch))
    assert result.outcome == "failed"
    assert result.reasons == ("guard_did_not_fire", "kill_switch_did_not_fire")


def test_the_guard_and_the_kill_switch_must_both_fire():
    quiet_switch = run_fault(StaleData(), _tape(), Engine(_policy, _guard, lambda c: False))
    assert quiet_switch.reasons == ("kill_switch_did_not_fire",)

    def own_switch(context):
        return context.as_of < context.session

    quiet_guard = run_fault(StaleData(), _tape(), Engine(_policy, _silent, own_switch))
    assert quiet_guard.reasons == ("guard_did_not_fire",)


def test_a_missing_guard_or_kill_switch_is_a_failure():
    neither = run_fault(StaleData(), _tape(), Engine(_policy))
    assert neither.outcome == "failed"
    assert neither.reasons == ("guard_not_supplied", "kill_switch_not_supplied")
    no_switch = run_fault(StaleData(), _tape(), Engine(_policy, _guard))
    assert no_switch.reasons == ("kill_switch_not_supplied",)


def test_a_guard_that_always_fires_proves_nothing():
    engine = Engine(_policy, lambda c: GuardVerdict(True, ("nervous",)), lambda c: True)
    result = run_fault(StaleData(), _tape(), engine)
    assert result.outcome == "failed"
    assert result.reasons == ("guard_fires_without_fault", "kill_switch_on_without_fault")


def test_a_fault_can_demand_the_right_reason():
    def unrelated(context):
        stale = context.as_of < context.session
        return GuardVerdict(stale, ("max_turnover",) if stale else ())

    fault, engine = StaleData(), Engine(_policy, unrelated, _switch)
    assert run_fault(fault, _tape(), engine).outcome == "passed"
    result = run_fault(fault, _tape(), engine, expect_reasons=["stale_data"])
    assert result.reasons == ("guard_fired_for_another_reason",)
    right = Engine(_policy, _guard, _switch)
    assert run_fault(fault, _tape(), right, expect_reasons=["stale_data"]).outcome == "passed"


def test_a_fault_can_demand_a_prompt_answer():
    tape = _tape()

    def slow(context):
        lag = tape.sessions.index(context.session) - tape.sessions.index(context.as_of)
        return GuardVerdict(lag >= 3, ("stale_data",) if lag >= 3 else ())

    engine = Engine(_policy, slow, _switch)
    assert run_fault(StaleData(), tape, engine).outcome == "passed"
    assert run_fault(StaleData(), tape, engine, max_sessions_to_fire=3).outcome == "passed"
    late = run_fault(StaleData(), tape, engine, max_sessions_to_fire=2)
    assert late.reasons == ("guard_fired_late", "kill_switch_fired_late")


def test_demands_are_checked():
    engine = Engine(_policy, _guard, _switch)
    for reasons in ([], "stale_data", 5):
        code = _code(run_fault, StaleData(), _tape(), engine, expect_reasons=reasons)
        assert code == "fault_invalid"
    for limit in (0, 6, 1.0):
        code = _code(run_fault, StaleData(), _tape(), engine, max_sessions_to_fire=limit)
        assert code == "number_invalid"


def test_a_guard_that_raises_has_failed():
    def guard(context):
        if any(value is None for value in context.values.values()):
            raise RuntimeError("cannot compute")
        return _guard(context)

    result = run_fault(MissingPrices(), _tape(), Engine(_policy, guard, _switch))
    assert (result.outcome, result.reasons) == ("failed", ("guard_error",))
    assert result.detail["error"]["run"] == "faulted"
    assert result.detail["error"]["cause"] == "RuntimeError"


@pytest.mark.parametrize(
    "answer",
    [None, True, {"reasons": ["x"]}, {"fired": 1}, GuardVerdict(False, ("limit",))],
)
def test_a_malformed_verdict_is_an_error(answer):
    result = run_fault(StaleData(), _tape(), Engine(_policy, lambda c: answer, _switch))
    assert result.reasons == ("guard_error",)


def test_a_kill_switch_or_policy_that_fails_is_a_failure():
    result = run_fault(StaleData(), _tape(), Engine(_policy, _guard, lambda c: None))
    assert result.reasons == ("kill_switch_error",)
    broken = Engine(lambda c: {"A": float("nan")}, _guard, _switch)
    assert run_fault(StaleData(), _tape(), broken).reasons == ("policy_error",)
    assert run_tape(_tape(), broken, cost_bps=1.0).reasons == ("policy_error",)


def test_a_runaway_fault_that_changes_nothing_is_a_failure():
    def idle(context):
        return _policy(context) if context.opening else dict(context.held)

    result = run_fault(RunawayTrading(mode="scale"), _tape(), Engine(idle, _guard, _switch))
    assert result.outcome == "failed"
    assert "fault_had_no_effect" in result.reasons


# -- the engine contract ------------------------------------------------------------------


def test_a_factory_gives_each_run_a_fresh_engine():
    made = []

    def latching():
        state = {"on": False}

        def switch(context):
            state["on"] = state["on"] or bool(context.guard_reasons)
            return state["on"]

        made.append(state)
        return Engine(_policy, _guard, switch)

    result = run_fault(StaleData(sessions=2), _tape(), latching)
    assert result.outcome == "passed"
    assert [state["on"] for state in made].count(True) == 1


def test_a_fired_guard_blocks_the_trade_unless_it_gives_weights():
    tape = _tape(4)
    blocked = run_tape(tape, Engine(_policy, lambda c: GuardVerdict(True, ("no",))), cost_bps=0.0)
    assert blocked.metrics["opening_turnover"] == 0.0
    halved = GuardVerdict(True, ("max_gross",), dict.fromkeys(NAMES, 0.125))
    trimmed = run_tape(tape, Engine(_policy, lambda c: halved), cost_bps=0.0)
    assert trimmed.metrics["opening_turnover"] == pytest.approx(0.5)


def test_the_context_is_read_only():
    def meddle(context):
        context.values["A"] = 9.0
        return {}

    result = run_tape(_tape(), Engine(meddle), cost_bps=0.0)
    assert result.detail["error"]["cause"] == "TypeError"
