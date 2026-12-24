"""The policy rebalance runner, its schedule, comparison and command (tessera-trading-policy)."""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import shlex
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("tessera-trading-book", "tessera-trading-policy"):
    if str(_PACKAGES / _name / "src") not in sys.path:
        sys.path.insert(0, str(_PACKAGES / _name / "src"))

import tessera_trading_book as book  # noqa: E402
import tessera_trading_policy as policy  # noqa: E402
from tessera_trading_policy import cli  # noqa: E402
from tessera_trading_policy.runner import rank_records  # noqa: E402

SOURCE = _PACKAGES / "tessera-trading-policy" / "src" / "tessera_trading_policy"
SMALL = {"names": 8, "periods": 8}


def _run(edge=0.002, tape=None, limits=None, guard=None, **spec):
    return policy.run_policy(
        tape or policy.synthetic_tape(edge=edge, **SMALL),
        policy.benchmark_spec(**spec),
        limits or policy.benchmark_limits(),
        guard_limits=guard,
    )


def _bytes(run):
    return json.dumps([r.to_dict() for r in run.records], sort_keys=True)


def test_equal_inputs_give_byte_equal_chained_records():
    first, second = _run(), _run()
    assert _bytes(first) == _bytes(second)
    records = first.records
    assert policy.verify_decisions(records)
    assert any(r.trades for r in records)
    for record in records:
        assert (record.mode, record.live_execution) == ("dry_run", "disabled")
        assert record.synthetic is True and record.solver.status == "solved"
        assert record.rollout.label == "model_derived"
    assert {r.mode for r in _run(mode="paper").records} == {"paper"}


def test_a_changed_or_missing_record_breaks_the_chain():
    records = _run().records
    forged = dataclasses.replace(records[3], weights={})
    assert not policy.verify_decisions([*records[:3], forged, *records[4:]])
    assert not policy.verify_decisions(records[:3] + records[4:])


def _redigested(record, **fields):
    """``record`` with changed fields and a digest that matches them."""
    changed = dataclasses.replace(record)
    for name, value in fields.items():
        object.__setattr__(changed, name, value)
    object.__setattr__(changed, "record_digest", changed.computed_digest())
    return changed


def test_a_live_or_unknown_record_does_not_verify_even_with_a_matching_digest():
    first = _run().records[0]
    assert policy.verify_decisions([_redigested(first)])
    for fields in ({"mode": "live"}, {"format": "other-v1"}, {"live_execution": "enabled"}):
        assert not policy.verify_decisions([_redigested(first, **fields)]), fields


def test_a_missing_tail_needs_the_expected_head_or_length():
    records = _run().records
    head = {"expected_head": records[-1].record_digest}
    length = {"expected_length": len(records)}
    assert policy.verify_decisions(records, **head, **length)
    for short in (records[:-1], ()):
        assert policy.verify_decisions(short)
        assert not policy.verify_decisions(short, **head)
        assert not policy.verify_decisions(short, **length)


def _with_forecast(step, **changes):
    return dataclasses.replace(step, forecasts=dataclasses.replace(step.forecasts, **changes))


def test_summary_says_where_the_forecasts_came_from():
    tape = policy.synthetic_tape(names=4, periods=3)
    supplied = [_with_forecast(step, synthetic=False) for step in tape]
    gap = dataclasses.replace(tape[1], forecasts=None)
    for steps, label in (
        ([tape[0], gap, tape[2]], "synthetic"),
        ([supplied[0], gap, supplied[2]], "supplied"),
        ([tape[0], gap, supplied[2]], "mixed"),
        ([dataclasses.replace(step, forecasts=None) for step in tape], "none"),
    ):
        compared = policy.compare_books(steps, policy.benchmark_spec(), policy.benchmark_limits())
        assert compared.summary()["inputs"] == label


def test_a_stale_forecast_keeps_its_own_time_in_every_record():
    tape = list(policy.synthetic_tape(names=4, periods=2))
    old, cutoff = "2015-01-05T21:00:00Z", tape[1].forecasts.as_of
    rows = tuple(dataclasses.replace(row, as_of=old) for row in tape[1].forecasts.rows)
    tape[1] = _with_forecast(tape[1], rows=rows)
    fresh, stale = _run(tape=tape).records
    assert fresh.forecast_as_of == fresh.cutoff == tape[0].forecasts.as_of
    assert (stale.forecast_as_of, stale.cutoff) == (old, cutoff)
    assert {row["as_of"] for row in rank_records(tape[1].forecasts)} == {old}


def test_a_later_period_does_not_change_an_earlier_record():
    tape = policy.synthetic_tape(**SMALL)
    assert _run(tape=tape[:5]).records == _run(tape=tape).records[:5]


def test_scenarios_are_recorded_and_never_move_a_weight():
    first, second = _run(scenario_seed=1), _run(scenario_seed=2)
    assert first.records[0].rollout != second.records[0].rollout
    assert [r.weights for r in first.records] == [r.weights for r in second.records]


def test_solver_failure_and_no_signal_leave_an_empty_book_empty():
    failed = _run(solver_max_iterations=1).records
    assert {r.fallback_reason for r in failed} == {"solver:max_iterations"}
    silent = _run(edge=0.0).records
    assert {r.solver.status for r in silent} == {"no_signal"}
    assert not any(r.trades or r.weights for r in (*failed, *silent))


def test_a_period_without_a_forecast_is_recorded_without_a_plan():
    tape = list(policy.synthetic_tape(**SMALL))
    tape[4] = dataclasses.replace(tape[4], forecasts=None)
    run = _run(tape=tape)
    assert (run.records[4].solver, run.records[4].plan_digest) == (None, None)
    assert not run.records[4].trades and policy.verify_decisions(run.records)


def test_limits_hold_in_every_period():
    limits = policy.benchmark_limits()
    for record in _run().records:
        assert all(0.0 < w <= limits.max_position_weight + 1e-9 for w in record.weights.values())
        assert sum(record.weights.values()) <= limits.max_gross + 1e-9
        assert all(t.unscheduled_weight == 0.0 for t in record.schedule.trades)


def test_plan_limits_must_be_inside_the_guard():
    guard = book.GuardLimits(max_position_weight=0.1)
    with pytest.raises(policy.PolicyError, match="limits_outside_guard"):
        _run(guard=guard)


@dataclasses.dataclass(frozen=True)
class _Order:
    symbol: str
    side: str
    weight: float


def test_schedule_caps_participation_and_reports_the_rest():
    orders = [_Order("B", "sell", 0.01), _Order("A", "buy", 0.10)]
    adv = {"A": 1e6, "B": 1e8}
    spec = policy.benchmark_spec(schedule_slices=4)
    schedule = policy.build_schedule(orders, spec, capital_usd=1e6, adv_usd=adv)
    a, b = schedule.trades
    assert (schedule.kind, a.symbol, b.symbol) == ("intent_only", "A", "B")
    assert a.slices == pytest.approx((0.0125,) * 4)
    assert a.unscheduled_weight == pytest.approx(0.05)
    assert a.max_participation == pytest.approx(0.05)
    assert b.slices == pytest.approx((0.0025,) * 4) and b.unscheduled_weight == 0.0

    profile = (0.4, 0.1, 0.1, 0.4)
    vwap = policy.benchmark_spec(schedule_style="vwap", schedule_slices=4, volume_profile=profile)
    loose = policy.build_schedule(orders, vwap, capital_usd=None, adv_usd={})
    assert loose.cap_status == "not_checked"
    assert loose.trades[0].slices == pytest.approx([0.1 * share for share in profile])


def test_comparison_runs_three_books_on_one_tape():
    tape = policy.synthetic_tape(**SMALL)
    summary = policy.compare_books(
        tape, policy.benchmark_spec(), policy.benchmark_limits()
    ).summary()
    assert set(summary["books"]) == {"policy", "rank_buffer", "do_nothing"}
    assert {len(b["net_returns"]) for b in summary["books"].values()} == {len(tape)}
    assert (summary["inputs"], summary["fills"]) == ("synthetic", "simulated")
    assert (summary["mode"], summary["live_execution"]) == ("dry_run", "disabled")
    assert summary["chain"]["verified"] is True


def _compare(*extra):
    return cli.main(["policy", "compare", "--names", "6", "--periods", "4", *extra])


def test_command_prints_the_same_json_each_time(capsys):
    assert _compare("--records") == 0
    first = capsys.readouterr().out
    assert _compare("--records") == 0
    assert capsys.readouterr().out == first
    printed = json.loads(first)
    assert printed["mode"] == "dry_run" and printed["live_execution"] == "disabled"
    assert len(printed["records"]) == 4 and printed["tape"]["periods"] == 4


@pytest.mark.parametrize(
    "page", ["docs/trading-policy-engine.md", "packages/tessera-trading-policy/README.md"]
)
def test_documented_commands_parse(page):
    lines = (_PACKAGES.parent / page).read_text("utf-8").splitlines()
    prefixes = ("tessera trading ", "python -m tessera_trading_policy.cli ")
    found = [line.removeprefix(p) for p in prefixes for line in lines if line.startswith(p)]
    parser = argparse.ArgumentParser()
    cli.add_parser(parser.add_subparsers(required=True))
    mounted, standalone = (
        parser.parse_args(shlex.split(line.replace("<state>", "state"), comments=True))
        for line in found
    )
    assert (mounted.state_dir, mounted.seed) == (Path("state"), 0)
    assert (standalone.state_dir, standalone.seed) == (None, 0)


def test_command_runs_a_pinned_rank_spec(tmp_path, capsys):
    spec = policy.benchmark_spec(return_source="pinned_rank", rank_scale_1d=0.005)
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec.to_dict()), "utf-8")
    assert _compare("--spec", str(path)) == 0
    assert json.loads(capsys.readouterr().out)["solver_status"] == {"solved": 4}


def test_command_refusals(tmp_path, capsys):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(policy.benchmark_spec().to_dict() | {"mode": "live"}), "utf-8")
    for extra, code in (
        (["--spec", str(spec)], "live_execution_refused"),
        (["--spec-digest", "0" * 64], "policy_spec_digest_mismatch"),
        (["--periods", "0"], "forecast_input_invalid"),
        (["--edge", "nan"], "forecast_input_invalid"),
    ):
        assert _compare(*extra) == 2
        out = capsys.readouterr()
        assert out.out == "" and out.err.startswith(f"{code}: ")
    # With a state directory the module must be enabled there.
    assert cli.main(["policy", "--state-dir", str(tmp_path), "compare"]) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled: ")


def test_package_imports_no_network_process_or_broker_module():
    allowed = {"__future__", "tessera_trading", "tessera_trading_book"}
    optional = {"tessera_trading_forecast", "tessera_control"}  # inside functions only
    pure = {
        "argparse", "collections", "dataclasses", "datetime", "enum", "functools", "hashlib",
        "itertools", "json", "math", "os", "pathlib", "random", "statistics", "sys", "typing",
    }  # fmt: skip
    for path in sorted(SOURCE.glob("*.py")):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = {node.module.split(".")[0]}
            elif isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            else:
                continue
            assert roots <= allowed | optional | pure, (path.name, roots)
            assert not (roots & optional and node in tree.body), path.name
