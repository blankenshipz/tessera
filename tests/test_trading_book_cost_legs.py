"""Cost legs, cost forms, capacity and the replay command (tessera-trading-book)."""

from __future__ import annotations

import argparse
import importlib
import json
import math
import random
import sys
import tomllib
from pathlib import Path

import pytest
from trading_package import trading

trading()
_PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-book"
if str(_PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(_PACKAGE / "src"))

import tessera_trading_book as book  # noqa: E402
from tessera_trading_book import cli  # noqa: E402

turnover = importlib.import_module("tessera_trading.turnover")
HALF, SUM = turnover.TurnoverConvention.HALF_SUM, turnover.TurnoverConvention.SUM_ABS


def _books(seed, count=40):
    rng = random.Random(seed)
    books = []
    for _ in range(2):
        raw = {f"S{i}": rng.random() for i in range(count) if rng.random() < 0.7}
        total = math.fsum(raw.values()) * 1.0001
        books.append({name: value / total for name, value in raw.items()})
    return books


@pytest.mark.parametrize("convention", [HALF, SUM])
@pytest.mark.parametrize("seed", range(5))
def test_legs_match_the_turnover_module_and_pass_the_cross_check(convention, seed):
    before, after = _books(seed)
    legs = book.period_legs(before, after, convention)
    k = 0.5 if convention is HALF else 1.0
    assert legs.turnover == pytest.approx(
        turnover.turnover_between(before, after, convention), abs=1e-14
    )
    traded = legs.buys + legs.sells
    assert abs(legs.turnover - k * traded) <= 1e-9 * max(1.0, traded)
    assert book.legs_agree(legs.turnover, legs.buys, legs.sells, convention)
    assert not book.legs_agree(legs.turnover + 1e-6, legs.buys, legs.sells, convention)


def test_first_period_pays_for_building_the_book():
    legs = book.period_legs(None, {"A": 0.5, "B": 0.5}, HALF)
    assert (legs.buys, legs.sells, legs.turnover) == (1.0, 0.0, 0.5)


def test_both_turnover_bases():
    target, returns = {"A": 0.5, "B": 0.5}, {"A": 1.0, "B": 0.0}
    by_target = book.pre_trade_weights(target, returns, "previous_target")
    drifted = book.pre_trade_weights(target, returns, "drifted_pre_trade")
    assert by_target == target
    assert drifted == pytest.approx({"A": 2 / 3, "B": 1 / 3})
    with pytest.raises(ValueError, match="turnover_basis"):
        book.pre_trade_weights(target, returns, "other")

    market = {"dollar_volume": {"A": 1.0, "B": 1.0, "C": 1.0, "D": 1.0}}
    scores = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0}
    turned = {}
    for basis in book.TURNOVER_BASES:
        config = book.PlannerConfig(cost_bps_per_side=10, turnover_basis=basis)
        planner = book.RankBufferPlanner(config)
        state = book.BookState()
        for period, moves in [("2026-01-05", {}), ("2026-01-06", returns)]:
            inputs = book.MarketInputs(returns=moves, **market)
            plan = planner.plan(
                scores, book.PlanningState(period, state, inputs), book.BookLimits()
            )
            state = plan.next_state
        assert plan.turnover_basis == basis
        turned[basis] = plan.turnover
    assert turned == {"previous_target": 0.0, "drifted_pre_trade": pytest.approx(1 / 6)}


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("basis", book.TURNOVER_BASES)
def test_the_turnover_basis_never_rebalances_the_physical_book(basis, planned):
    """A and B are bought at 0.5 each, A doubles, nothing trades, then A gains 10%."""
    market = book.MarketInputs(dollar_volume={"A": 1.0, "B": 1.0})
    scores = {"A": 2.0, "B": 1.0}
    hold = scores if planned else None
    tape = [
        book.ReplayPeriod("2026-01-05", {"A": 10.0, "B": 10.0}, market, scores),
        book.ReplayPeriod("2026-01-06", {"A": 20.0, "B": 10.0}, market, hold),
        book.ReplayPeriod("2026-01-07", {"A": 22.0, "B": 10.0}, market, hold),
    ]
    config = book.PlannerConfig(
        cost_bps_per_side=10,
        turnover_basis=basis,
        rank_buffer=book.RankBufferConfig(1.0, 1.0),
        band_weight=0.5,  # wide enough that a plan suppresses the whole drift
    )
    result = book.replay_book(tape, config, book.BookLimits())
    assert result.weights[0] == {"A": 0.5, "B": 0.5}
    assert result.weights[1] == pytest.approx({"A": 2 / 3, "B": 1 / 3})
    assert result.gross_returns == pytest.approx((0.0, 0.5, 0.1 * 2 / 3))
    assert all(record.orders == () == record.fills for record in result.records[1:])
    drift = 1 / 6 if basis == "previous_target" else 0.0
    assert result.turnover[1] == pytest.approx(drift)
    assert result.legs[1] == pytest.approx({"legs_buys": drift, "legs_sells": drift})
    if planned:
        plan = result.records[1].plan
        assert plan.previous_weights == plan.target_weights == plan.next_state.weights
        assert plan.turnover == result.turnover[1]
        assert book.period_legs(plan.turnover_reference, plan.target_weights, HALF).turnover == (
            plan.turnover
        )


def test_limits_and_guard_act_on_the_drifted_book_on_either_basis():
    market = book.MarketInputs(dollar_volume={"A": 1.0, "B": 1.0})
    tape = [
        book.ReplayPeriod("2026-01-05", {"A": 10.0, "B": 10.0}, market, {"A": 2.0, "B": 1.0}),
        book.ReplayPeriod("2026-01-06", {"A": 20.0, "B": 10.0}, market),
    ]
    for basis in book.TURNOVER_BASES:
        config = book.PlannerConfig(
            cost_bps_per_side=10,
            turnover_basis=basis,
            rank_buffer=book.RankBufferConfig(1.0, 1.0),
        )
        guard = book.GuardLimits(max_position_weight=0.6)
        result = book.replay_book(tape, config, book.BookLimits(), guard_limits=guard)
        (order,) = result.records[1].orders
        assert (order.symbol, order.side) == ("A", "sell")
        assert order.weight == pytest.approx(2 / 3 - 0.6)


@pytest.mark.parametrize(
    "name",
    ["turnover", "net_return", "gross_return", "max_participation", "buys_cost", "sells_cost"],
)
def test_a_leg_may_not_take_a_summary_series_name(name, tmp_path, capsys):
    for names in ({"buys": name}, {"sells": name}):
        with pytest.raises(ValueError, match="reserved"):
            book.LegNames(**names)
    path = tmp_path / "bundle.json"
    config = {"cost_bps_per_side": 10, "leg_names": {"buys": name}}
    path.write_text(json.dumps(_bundle() | {"config": config}), "utf-8")
    assert cli.main(["book", "replay", "--input", str(path)]) == 2
    assert "reserved" in capsys.readouterr().err


def test_declared_series_names_and_buckets_sum_to_the_totals():
    names = book.LegNames("evidence_bought", "evidence_sold")
    before, after = _books(11)
    bucket_of = {s: f"liq_q{int(s[1:]) % 3}" for s in {*before, *after}}
    ids = ["liq_q0", "liq_q1", "liq_q2", "liq_q3"]
    parts = book.bucket_legs(before, after, bucket_of, ids, names)
    legs = book.period_legs(before, after, HALF)
    assert len(parts) == 8 and parts["evidence_bought__liq_q3"] == 0.0
    for name, total in book.leg_values(legs, names).items():
        summed = math.fsum(v for key, v in parts.items() if key.startswith(name + "__"))
        assert summed == pytest.approx(total, abs=1e-14)
    with pytest.raises(ValueError, match="no declared bucket"):
        book.bucket_legs(before, after, {}, ids)
    with pytest.raises(ValueError, match="different"):
        book.LegNames("same", "same")
    assert book.leg_series([{"b": 1.0, "a": 2.0}, {"a": 3.0, "b": 4.0}]) == {
        "a": [2.0, 3.0],
        "b": [1.0, 4.0],
    }
    with pytest.raises(ValueError, match="same leg series"):
        book.leg_series([{"a": 1.0}, {"b": 1.0}])


def test_flat_cost_is_ten_bps_a_side_twenty_for_a_full_switch():
    for convention in (HALF, SUM):
        legs = book.period_legs({"A": 1.0}, {"B": 1.0}, convention)
        assert book.flat_cost(legs.turnover, convention, 10) == pytest.approx(20 / 10_000)
    assert book.flat_cost(1.0, HALF, 10, declared_bps_per_turn=20) == pytest.approx(0.002)
    with pytest.raises(turnover.TurnoverCostMismatch):
        book.flat_cost(1.0, HALF, 10, declared_bps_per_turn=10)


def test_square_root_impact_and_participation():
    changes, adv = {"A": 0.1, "B": -0.2, "C": 0.0}, {"A": 1e8, "B": 1e8}
    rates = book.participation(changes, 1e7, adv)
    assert rates == pytest.approx({"A": 0.01, "B": 0.02})
    assert book.max_participation(changes, 1e7, adv) == pytest.approx(0.02)
    assert book.max_participation({}, 1e7, {}) == 0.0
    assert book.max_participation_series([changes, {}], 1e7, [adv, adv]) == [rates["B"], 0.0]
    assert book.impact_bps(0.01, 0.02, 1.0) == pytest.approx(20.0)
    assert book.impact_bps(0.04, 0.02, 1.0) == pytest.approx(40.0)
    cost = book.impact_cost({"A": 0.1}, 1e7, adv, {"A": 0.02}, 1.0)
    assert cost == pytest.approx(0.1 * 20 / 10_000)
    for bad in [{"B": 1e8}, {"A": 0.0, "B": 1e8}]:
        with pytest.raises(ValueError, match="ADV"):
            book.participation(changes, 1e7, bad)
    for arguments in [(-0.1, 0.02, 1.0), (0.1, math.nan, 1.0), (0.1, 0.02, -1.0)]:
        with pytest.raises(ValueError):
            book.impact_bps(*arguments)


def test_capacity_curve_falls_with_capital():
    adv, sigma = {"A": 1e8}, {"A": 0.02}
    periods = [
        book.CapacityPeriod(0.01, {"A": 0.5}, adv, sigma),
        book.CapacityPeriod(0.01, {}, adv, sigma),
    ]
    small, large = book.capacity_curve(
        periods, [1e6, 1e8], impact_coeff=1.0, bps_per_side=10, max_participation_rate=0.05
    )
    assert small.flat_cost == large.flat_cost == pytest.approx(0.5 * 0.001 / 2)
    assert large.impact_cost == pytest.approx(10 * small.impact_cost)  # square root of 100
    assert small.net_return > large.net_return
    assert large.net_return == pytest.approx(0.01 - large.flat_cost - large.impact_cost)
    assert (small.max_participation, small.breach_fraction) == (pytest.approx(0.005), 0.0)
    assert (large.max_participation, large.breach_fraction) == (pytest.approx(0.5), 0.5)


@pytest.mark.parametrize("convention", [HALF, SUM])
def test_break_even_cost_zeroes_the_net_return(convention):
    gross, turned = [0.01, -0.002, 0.004], [0.5, 0.1, 0.2]
    result = book.break_even_cost(gross, turned, convention)
    assert result.status == "ok"
    net = math.fsum(
        g - book.flat_cost(t, convention, result.bps_per_side)
        for g, t in zip(gross, turned, strict=True)
    )
    assert net == pytest.approx(0.0, abs=1e-15)
    ratio = 2.0 if convention is HALF else 1.0
    assert result.bps_per_turn == pytest.approx(ratio * result.bps_per_side)


def test_break_even_cost_has_no_value_without_turnover_or_profit():
    assert book.break_even_cost([0.01], [0.0], HALF).status == "no_turnover"
    losing = book.break_even_cost([-0.01], [1.0], HALF)
    assert (losing.status, losing.bps_per_side) == ("negative_gross", None)
    assert book.break_even_cost([0.0], [1.0], HALF).bps_per_side == 0.0


def _bundle():
    periods = []
    for day, (a, b, c, d) in enumerate(
        [(10, 10, 10, 10), (12, 9, 10, 10), (6, 9, 11, 10), (6, 9, 12, 10)]
    ):
        periods.append(
            {
                "period": f"2026-01-{5 + day:02d}",
                "prices": {"AAA": a, "BBB": b, "CCC": c, "DDD": d},
                "dollar_volume": {"AAA": 4e6, "BBB": 3e6, "CCC": 2e6, "DDD": 1e6},
                "adv_usd": {"AAA": 4e6, "BBB": 3e6, "CCC": 2e6, "DDD": 1e6},
                "buckets": {"AAA": "liq_q1", "BBB": "liq_q1", "CCC": "liq_q2", "DDD": "liq_q2"},
                "forecasts": {"AAA": 4 - 2 * day, "BBB": 3, "CCC": 2, "DDD": 1},
            }
        )
    del periods[1]["forecasts"]
    return {
        "format": "tessera-trading-book-replay-v1",
        "label": "synthetic",
        "config": {"cost_bps_per_side": 10, "bucket_ids": ["liq_q1", "liq_q2"]},
        "limits": {"capital_usd": 1e6},
        "guard": {"max_position_weight": 0.5},
        "periods": periods,
    }


def _mounted():
    parser = argparse.ArgumentParser(prog="tessera")
    trading_parser = parser.add_subparsers(dest="command").add_parser("trading")
    cli.add_parser(trading_parser.add_subparsers(dest="trading_area", required=True))
    return parser


def test_mounted_replay_command_end_to_end_with_the_module_enabled(tmp_path, capsys, monkeypatch):
    from tessera_control import research_modules

    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(_bundle()), "utf-8")
    arguments = _mounted().parse_args(
        ["trading", "book", "--state-dir", str(tmp_path), "replay", "--input", str(path)]
    )
    assert arguments.handler(arguments) == 0
    text = capsys.readouterr().out
    out = json.loads(text)
    series = out["series"]
    assert out["fills"] == "simulated" and out["chain"]["verified"] is True
    assert out["periods"][1]["decisions"] is None  # no forecasts: the guard alone may act
    for index, turned in enumerate(series["turnover"]):
        buys, sells = series["legs_buys"][index], series["legs_sells"][index]
        assert book.legs_agree(turned, buys, sells, HALF)
        for leg in ("legs_buys", "legs_sells"):
            parts = series[f"{leg}__liq_q1"][index] + series[f"{leg}__liq_q2"][index]
            assert parts == pytest.approx(series[leg][index], abs=1e-14)
        cost = series["gross_return"][index] - series["net_return"][index]
        assert cost == pytest.approx(turned * 20 / 10_000)
    assert max(series["max_participation"]) > 0
    assert len(out["guard_cost"]["guard_trim_cost"]) == 4
    assert out["do_nothing"]["metrics"]["periods"] == 4
    assert "records" not in out

    # The standalone form prints the same bytes.
    assert cli.main(["book", "replay", "--input", str(path)]) == 0
    assert capsys.readouterr().out == text


def test_standalone_replay_needs_no_instance(tmp_path, capsys, monkeypatch):
    def looked(_state_dir):
        raise AssertionError("a standalone replay looked at an instance")

    monkeypatch.setattr(cli, "_module_problem", looked)
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(_bundle()), "utf-8")
    assert cli.main(["book", "replay", "--records", "--input", str(path)]) == 0
    records = json.loads(capsys.readouterr().out)["records"]
    assert len(records) == 4
    plan = records[0]["plan"]
    assert plan["plan_id"] == plan["plan_digest"]
    assert plan["cost_model"] == {"bps_per_side": 10.0}


def test_replay_command_refuses_while_the_module_is_not_enabled(tmp_path, capsys, monkeypatch):
    from tessera_control.store import initialize_state

    state = tmp_path / "state"
    initialize_state(state)
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(_bundle()), "utf-8")
    for state_dir in (state, tmp_path / "missing"):
        arguments = _mounted().parse_args(
            ["trading", "book", "--state-dir", str(state_dir), "replay", "--input", str(path)]
        )
        assert arguments.handler(arguments) == 2
        captured = capsys.readouterr()
        assert captured.err.startswith("trading_module_disabled:") and captured.out == ""
    assert not (tmp_path / "missing").exists()

    # No --state-dir falls back to the environment, and there is no flag around the check.
    monkeypatch.setenv("TESSERA_STATE_DIR", str(state))
    arguments = _mounted().parse_args(["trading", "book", "replay", "--input", str(path)])
    assert arguments.handler(arguments) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled:")
    with pytest.raises(SystemExit):
        _mounted().parse_args(["trading", "book", "replay", "--offline", "--input", str(path)])
    assert "--offline" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"format": "other"}, "format must be"),
        ({"extra": 1}, "unknown field 'extra'"),
        ({"config": {}}, "cost_bps_per_side"),
        ({"limits": {"max_postion": 1}}, "unknown field"),
        ({"periods": []}, "non-empty"),
        ({"periods": [{"period": "2026-01-05"}]}, "needs"),
        ({"guard": {"wind_down": 3}}, "list of fractions"),
        ({"config": {"cost_bps_per_side": "10"}}, "must be a number"),
    ],
)
def test_replay_command_refuses_a_bad_bundle(tmp_path, capsys, change, message):
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(_bundle() | change), "utf-8")
    assert cli.main(["book", "replay", "--input", str(path)]) == 2
    error = capsys.readouterr().err
    assert error.startswith("book_replay_invalid:") and message in error


def test_replay_command_reports_arithmetic_and_lookup_errors(tmp_path, capsys, monkeypatch):
    path = tmp_path / "bundle.json"
    bundle = _bundle()
    bundle["periods"][0]["prices"]["AAA"] = 10**400  # too large for a float: OverflowError
    path.write_text(json.dumps(bundle), "utf-8")
    assert cli.main(["book", "replay", "--input", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("book_replay_invalid:") and captured.out == ""

    for error in (KeyError("AAA"), ZeroDivisionError("division by zero"), TypeError("bad")):

        def fail(*_args, _error=error, **_options):
            raise _error

        monkeypatch.setattr(cli, "replay_bundle", fail)
        assert cli.main(["book", "replay", "--input", str(path)]) == 2
        message = capsys.readouterr().err
        assert message.startswith("book_replay_invalid:") and str(error) in message


def test_the_distribution_declares_its_command_and_only_a_peer():
    project = tomllib.loads((_PACKAGE / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["dependencies"] == ["tessera-trading"]
    assert project["entry-points"] == {
        "tessera.trading.cli": {"book": "tessera_trading_book.cli:add_parser"}
    }
