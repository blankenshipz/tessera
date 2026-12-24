"""Paper execution, order records, the execution-slice format and the CLI (S22, items 9, 10, 12).

Synthetic plans and prices only. Nothing here is sent anywhere.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_control import research_modules, trading_plugins
from tessera_control.research_data_config import CONFIG_FILE, write_private
from tessera_control.store import initialize_state

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"),
)

from tessera_trading_tournament import season_ledger
from tessera_trading_tournament.commitments import FORECAST_FILE_FORMAT, forecast_bytes
from tessera_trading_tournament.orders import (
    SLICE_FORMAT,
    OrderLog,
    OrderRecord,
    refuse_broker_source,
    validate_slice,
)
from tessera_trading_tournament.paper import ApprovedPlan, OpenPrice, execute_plan, reconcile
from test_trading_tournament_commitments import (
    SETTINGS,
    TARGET,
    UNIVERSE,
    Clock,
    assert_labelled,
    card,
    forecast_file,
    forecast_outcomes,
    forecast_quantiles,
    forecast_scores,
    refused,
    schedule,
)

PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament"
PLAN = {
    "plan_id": "plan-1",
    "decision_date": "2030-01-01",
    "target_weights": {"AAA": 0.5, "BBB": 0.3},
    "cost_model": {"bps_per_side": 10.0},
}


def opens(session: str = "2030-01-02", source: str = "synthetic", **prices: float) -> dict:
    found = prices or {"AAA": 100.0, "BBB": 50.0}
    return {name: OpenPrice(price, session, source) for name, price in found.items()}


def execute(plan=None, **changes) -> dict:
    market = {
        "positions": {},
        "cash": 10_000.0,
        "opens": opens(),
        "decision_prices": {"AAA": 99.0, "BBB": 51.0},
        **changes,
    }
    return execute_plan(PLAN if plan is None else plan, **market)


# -- paper execution -----------------------------------------------------------------------------


def test_a_plan_trades_to_its_weights_at_the_next_open_after_its_own_costs():
    result = execute()
    assert_labelled(result)
    # Value after costs solves v = 10000 - 0.001 * 0.8 * v.
    after = 10_000 / 1.0008
    assert result["cost"] == pytest.approx(0.0008 * after)
    assert result["positions"] == pytest.approx({"AAA": 0.5 * after / 100, "BBB": 0.3 * after / 50})
    assert result["cash"] == pytest.approx(0.2 * after)
    assert result["reconciliation"]["nav"] == pytest.approx(10_000 - result["cost"])
    assert result["session"] == "2030-01-02" and result["source"] == "paper_simulated"
    assert result["reconciliation"]["reconciled"] is True


def test_the_cost_comes_from_the_plan():
    free = execute({**PLAN, "cost_model": {"bps_per_side": 0}})
    dear = execute({**PLAN, "cost_model": {"bps_per_side": 100}})
    assert free["cost"] == 0.0 and free["cash"] == pytest.approx(2_000.0)
    assert dear["cost"] == pytest.approx(0.008 * 10_000 / 1.008)
    assert dear["bps_per_side"] == 100


def test_any_object_with_the_plans_fields_is_a_plan():
    plan = SimpleNamespace(**{**PLAN, "cost_model": SimpleNamespace(bps_per_side=10.0)})
    assert isinstance(plan, ApprovedPlan)
    assert execute(plan) == execute()


@pytest.mark.parametrize("field", sorted(PLAN))
def test_a_plan_without_one_of_its_fields_is_refused(field):
    with refused("plan_invalid"):
        execute({key: value for key, value in PLAN.items() if key != field})


def test_a_rebalance_sells_what_the_plan_dropped_and_charges_only_what_traded():
    result = execute(
        {**PLAN, "target_weights": {"AAA": 0.5}},
        positions={"AAA": 50.0, "CCC": 100.0},
        cash=0.0,
        opens=opens(AAA=100.0, CCC=50.0),
        decision_prices={"AAA": 100.0, "CCC": 50.0},
    )
    assert set(result["positions"]) == {"AAA"}
    sold = next(order for order in result["orders"] if order["name"] == "CCC")
    assert (sold["side"], sold["quantity"]) == ("sell", 100.0)
    traded = sum(order["quantity"] * order["fill_price"] for order in result["orders"])
    assert result["cost"] == pytest.approx(0.001 * traded)


def test_a_plan_already_held_trades_nothing_and_costs_nothing():
    result = execute(positions={"AAA": 50.0, "BBB": 60.0}, cash=2_000.0, decision_prices={})
    assert result["orders"] == [] and result["cost"] == 0.0 and result["cash"] == 2_000.0


@pytest.mark.parametrize("session", ["2030-01-01", "2029-12-31"])
def test_prices_at_or_before_the_decision_are_refused(session):
    with refused("not_next_open"):
        execute(opens=opens(session))


def test_a_period_with_nothing_held_or_planned_needs_its_session_stated():
    empty = {"plan": PLAN | {"target_weights": {}}, "positions": {}, "opens": {}, "cash": 500.0}
    with refused("not_next_open"):
        execute(**empty)
    for early in ("2030-01-01", "2029-12-31"):
        with refused("not_next_open"):
            execute(**empty, session=early)
    result = execute(**empty, session="2030-01-02")
    assert (result["session"], result["cash"], result["cost"]) == ("2030-01-02", 500.0, 0.0)
    assert result["orders"] == [] and result["positions"] == {}
    assert result["reconciliation"]["reconciled"] is True


def test_a_stated_session_must_be_that_of_the_opens():
    assert execute(session="2030-01-02") == execute()
    with refused("not_next_open"):
        execute(session="2030-01-03")


def test_prices_must_all_come_from_one_session():
    mixed = opens() | {"BBB": OpenPrice(50.0, "2030-01-03", "synthetic")}
    with refused("not_next_open"):
        execute(opens=mixed)


def test_a_missing_or_unlabelled_price_is_refused_not_guessed():
    with refused("price_missing"):
        execute(opens=opens(AAA=100.0))
    with refused("price_missing"):
        execute(decision_prices={"AAA": 99.0})
    with refused("price_invalid"):
        execute(opens={"AAA": 100.0, "BBB": 50.0})


@pytest.mark.parametrize("weights", [{"AAA": -0.1}, {"AAA": 0.7, "BBB": 0.4}])
def test_short_and_levered_plans_are_refused(weights):
    with refused("short_or_levered_not_modelled"):
        execute({**PLAN, "target_weights": weights})


def test_a_short_position_or_negative_cash_is_refused():
    with refused("short_not_modelled"):
        execute(positions={"AAA": -1.0})
    with refused("nav_not_positive"):
        execute(positions={"AAA": 1_000.0}, cash=-1.0)


# -- broker fills --------------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["broker_paper", "Broker", "some-broker-sandbox"])
def test_a_broker_price_or_fill_is_never_evidence(source):
    with refused("broker_paper_not_evidence"):
        opens(source=source)
    with refused("broker_paper_not_evidence"):
        order(source=source)
    with refused("broker_paper_not_evidence"):
        validate_slice(
            a_slice(
                filled=[
                    {"quantity": 1, "price": 10, "at": "2030-01-02T14:30:01Z", "source": source}
                ]
            )
        )


@pytest.mark.parametrize(
    "flag", ["broker_paper", "broker_fill", "is_broker_paper", "is_broker_fill"]
)
def test_a_record_flagged_as_a_broker_fill_is_refused_whatever_its_source(flag):
    for record in ({flag: True, "source": "x"}, SimpleNamespace(**{flag: True, "source": "x"})):
        with refused("broker_paper_not_evidence"):
            refuse_broker_source(record)
    refuse_broker_source({flag: False, "source": "synthetic"})


# -- reconciliation ------------------------------------------------------------------------------


def test_reconciliation_compares_each_name_with_the_tolerance():
    arguments = ({"AAA": 0.5, "BBB": 0.3}, {"AAA": 51.0, "BBB": 60.0}, {"AAA": 100.0, "BBB": 50.0})
    inside = reconcile(*arguments, 1_900.0, tolerance=0.011)
    outside = reconcile(*arguments, 1_900.0, tolerance=0.009)
    assert_labelled(inside)
    assert inside["reconciled"] is True and outside["reconciled"] is False
    rows = {row["name"]: row for row in outside["names"]}
    assert rows["AAA"]["difference"] == pytest.approx(0.01)
    assert rows["AAA"]["within_tolerance"] is False
    assert rows["BBB"]["within_tolerance"] is True


def test_an_unplanned_position_breaks_the_reconciliation():
    result = reconcile(
        {"AAA": 0.5}, {"AAA": 5.0, "ZZZ": 5.0}, {"AAA": 1.0, "ZZZ": 1.0}, 0.0, tolerance=0.01
    )
    rows = {row["name"]: row for row in result["names"]}
    assert result["reconciled"] is False
    assert rows["ZZZ"]["planned_weight"] == 0.0 and rows["ZZZ"]["simulated_weight"] == 0.5


def test_whole_share_rounding_is_shown_by_the_reconciliation():
    strict = execute(whole_shares=True)
    loose = execute(whole_shares=True, tolerance=0.02)
    assert strict["positions"] == {"AAA": 49.0, "BBB": 59.0}
    assert strict["reconciliation"]["reconciled"] is False
    assert loose["reconciliation"]["reconciled"] is True


def test_reconciliation_refuses_a_missing_price_and_a_negative_tolerance():
    with refused("price_missing"):
        reconcile({}, {"AAA": 1.0}, {}, 1.0, tolerance=0.01)
    with refused("invalid_number"):
        reconcile({}, {}, {}, 1.0, tolerance=-0.01)


# -- the order log -------------------------------------------------------------------------------


def order(**changes) -> OrderRecord:
    fields = {
        "order_id": "o1",
        "plan_id": "p1",
        "name": "AAA",
        "side": "buy",
        "quantity": 10.0,
        "decision_price": 100.0,
        "arrival_price": 101.0,
        "source": "synthetic",
        "filled_quantity": 10.0,
        "fill_price": 102.01,
    }
    return OrderRecord(**{**fields, **changes})


def test_execution_logs_decision_arrival_and_fill_prices_per_order():
    logged = {row["name"]: row for row in execute()["orders"]}
    assert set(logged) == {"AAA", "BBB"}
    first = logged["AAA"]
    assert_labelled(first)
    assert first["order_id"] == "plan-1:AAA" and first["plan_id"] == "plan-1"
    prices = (first["decision_price"], first["arrival_price"], first["fill_price"])
    assert prices == (99.0, 100.0, 100.0)
    assert first["filled_quantity"] == first["quantity"]


def test_slippage_is_a_cost_when_positive_on_either_side():
    bought, sold = order().to_dict(), order(side="sell").to_dict()
    assert bought["delay_bps"] == pytest.approx(100.0)
    assert bought["slippage_vs_arrival_bps"] == pytest.approx(100.0)
    assert bought["slippage_vs_decision_bps"] == pytest.approx(201.0)
    assert sold["slippage_vs_decision_bps"] == pytest.approx(-201.0)


def test_an_unfilled_order_has_no_fill_price_and_no_slippage():
    row = order(filled_quantity=0.0, fill_price=None).to_dict()
    assert_labelled(row)
    assert "fill_price" not in row and "slippage_vs_arrival_bps" not in row
    assert row["delay_bps"] == pytest.approx(100.0)


@pytest.mark.parametrize(
    "changes",
    [
        {"side": "hold"},
        {"filled_quantity": 11.0},
        {"filled_quantity": -1.0},
        {"fill_price": None},
        {"filled_quantity": 0.0},
    ],
)
def test_an_inconsistent_order_is_refused(changes):
    with refused("invalid_field"):
        order(**changes)


def test_the_order_log_only_grows_and_ids_are_unique():
    log = OrderLog()
    log.append(order())
    log.append(order(order_id="o2"))
    with refused("order_exists"):
        log.append(order(quantity=20.0))
    assert [row["order_id"] for row in log.records()] == ["o1", "o2"]
    assert log.records()[0]["quantity"] == 10.0


# -- the execution-slice format ------------------------------------------------------------------


def a_slice(**changes) -> dict:
    record = {
        "format": "tessera-trading-execution-slice-v1",
        "slice_id": "s1",
        "order_id": "o1",
        "name": "AAA",
        "side": "buy",
        "clock_id": "host-1",
        "timestamp": "2030-01-02T14:30:00Z",
        "known": {"as_of": "2030-01-02T14:29:59.5Z", "bid": 9.9, "ask": 10.1, "volume": 0},
        "sent": {"quantity": 100, "order_type": "limit", "limit_price": 10.0},
        "filled": [{"quantity": 60, "price": 10.0, "at": "2030-01-02T14:30:01Z"}],
        "randomized": False,
    }
    return {**record, **changes}


def test_a_slice_records_what_was_known_sent_and_filled_on_one_clock():
    assert SLICE_FORMAT == "tessera-trading-execution-slice-v1"
    result = validate_slice(a_slice(timestamp="2030-01-02T09:30:00-05:00"))
    assert_labelled(result)
    assert result["timestamp"] == "2030-01-02T14:30:00.000000Z"
    assert result["known"]["as_of"] == "2030-01-02T14:29:59.500000Z"
    assert result["filled"][0]["at"] == "2030-01-02T14:30:01.000000Z"
    assert validate_slice(result) == result
    assert validate_slice(a_slice(filled=[]))["filled"] == []


@pytest.mark.parametrize("field", sorted(set(a_slice()) - {"randomized"}))
def test_every_part_of_a_slice_is_required(field):
    record = a_slice()
    del record[field]
    with refused("slice_invalid"):
        validate_slice(record)


@pytest.mark.parametrize(
    "changes",
    [
        {"format": "tessera-trading-execution-slice-v2"},
        {"side": "hold"},
        {"extra": 1},
        {"evidence_class": "live"},
        {"notice": "This proves it."},
        {"randomized": 1},
        {"known": {"as_of": "2030-01-02T14:29:59Z", "bid": 10.2, "ask": 10.1}},
        {"known": {"as_of": "2030-01-02T14:29:59Z", "bid": 9.9, "ask": 10.1, "next_open": 11}},
        {"sent": {"quantity": 100, "order_type": "limit"}},
        {"sent": {"quantity": 100, "order_type": "market", "limit_price": 10.0}},
        {"filled": None},
        {"filled": [{"quantity": 101, "price": 10.0, "at": "2030-01-02T14:30:01Z"}]},
    ],
)
def test_a_malformed_slice_is_refused(changes):
    with refused("slice_invalid"):
        validate_slice(a_slice(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"known": {"as_of": "2030-01-02T14:30:00.1Z", "bid": 9.9, "ask": 10.1}},
        {"filled": [{"quantity": 1, "price": 10.0, "at": "2030-01-02T14:29:59Z"}]},
    ],
)
def test_a_slice_cannot_know_the_future_or_fill_before_it_was_sent(changes):
    with refused("slice_clock"):
        validate_slice(a_slice(**changes))


def test_a_time_without_an_offset_is_refused():
    with refused("invalid_time"):
        validate_slice(a_slice(timestamp="2030-01-02T14:30:00"))


@pytest.mark.parametrize("propensity", [0.25, 1.0])
def test_a_randomized_slice_carries_its_action_and_propensity(propensity):
    record = a_slice(randomized=True, action="cross", propensity=propensity)
    assert validate_slice(record)["propensity"] == propensity


@pytest.mark.parametrize(
    "changes",
    [
        {"randomized": True},
        {"randomized": True, "action": "cross"},
        {"randomized": True, "propensity": 0.5},
        {"randomized": True, "action": "cross", "propensity": 0.0},
        {"randomized": True, "action": "cross", "propensity": 1.01},
        {"randomized": False, "propensity": 0.5},
        {"randomized": False, "action": "cross"},
    ],
)
def test_a_missing_impossible_or_undeclared_propensity_is_refused(changes):
    with refused("slice_propensity"):
        validate_slice(a_slice(**changes))


# -- the command line ----------------------------------------------------------------------------


class Command:
    """``tessera trading tournament`` as core mounts it from the package's own entry point."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys) -> None:
        self.files, self.capsys, self.clock = tmp_path, capsys, Clock()
        self.state, self.root = tmp_path / "state", tmp_path / "data"
        initialize_state(self.state)
        self.root.mkdir(mode=0o700)
        write_private(self.state / CONFIG_FILE, json.dumps({"data_root": str(self.root)}))
        self.modules = ["tessera.trading"]
        monkeypatch.setattr(research_modules, "module_ids", lambda: tuple(self.modules))
        meta = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
        (group,) = meta["project"]["entry-points"].items()
        assert group[0] == "tessera.trading.cli"
        entries = [EntryPoint(name, value, group[0]) for name, value in group[1].items()]
        monkeypatch.setattr(
            trading_plugins, "_entry_points", lambda name: entries if name == group[0] else []
        )
        monkeypatch.setattr(
            season_ledger, "datetime", SimpleNamespace(now=lambda _zone: self.clock.now)
        )
        self.parser = argparse.ArgumentParser(prog="tessera")
        trading_plugins.add_trading_cli(self.parser.add_subparsers(dest="command"))

    def file(self, name: str, content) -> str:
        path = self.files / name
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return str(path)

    def call(self, *words: str) -> tuple[int, str, str]:
        arguments = self.parser.parse_args(
            ["trading", "tournament", "--state-dir", str(self.state), *words]
        )
        code = trading_plugins.run_trading_cli(arguments)
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    def ok(self, *words: str) -> dict:
        code, out, err = self.call(*words)
        assert (code, err) == (0, "")
        result = json.loads(out)
        assert_labelled(result)
        return result

    def refuses(self, code: str, *words: str) -> None:
        status, out, err = self.call(*words)
        assert (status, out) == (2, "") and err.startswith(f"{code}: ")


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    return Command(tmp_path, monkeypatch, capsys)


def test_the_cli_runs_a_season_from_registration_to_status(command):
    days = [day["trading_date"] for day in schedule(3)]
    card_file = command.file("card.json", card().to_dict())
    universe = command.file("universe.json", UNIVERSE)
    forecast = command.file(
        "forecast.jsonl",
        forecast_bytes([{"name": n, "forecast": float(i)} for i, n in enumerate(UNIVERSE)]),
    )
    outcomes = command.file(
        "outcomes.jsonl",
        forecast_bytes([{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)]),
    )
    registered = command.ok(
        "season", "register", "s1", "--card", card_file,
        "--universe", command.file("universe.json", UNIVERSE),
        "--schedule", command.file("schedule.json", schedule(3)),
    )  # fmt: skip
    assert registered["started"] is False and registered["gate_card_digest"] == card().digest
    assert (command.root / "tournament" / "s1" / "ledger.sqlite").is_file()
    command.refuses(
        "gate_card_edited", "season", "start", "s1",
        "--card", command.file("edited.json", card(clip_level=3.0).to_dict()),
    )  # fmt: skip
    command.ok("season", "start", "s1", "--card", card_file)
    settings = command.file("settings.json", SETTINGS)
    ident = command.ok("season", "contestant", "s1", "--label", "A", "--settings", settings)[
        "contestant_id"
    ]

    commit = ("commit", "s1", "--contestant", ident, "--file", forecast, "--universe", universe)
    command.clock.to(days[0], 13)
    assert command.ok(*commit, "--date", days[0])["status"] == "committed"
    command.clock.to(days[0], 21)
    scored = command.ok("score", "s1", "--date", days[0], "--outcomes", outcomes)
    assert scored["scores"][0]["value"] == pytest.approx(1.0)

    checks = [{"name": "feed", "passed": False, "affects_all": True, "detail": "empty"}]
    void = ("season", "void", "s1", "--checks", command.file("checks.json", checks))
    command.refuses("void_after_scores", *void, "--date", days[0])
    command.clock.to(days[1], 21)
    command.ok(*void, "--date", days[1])
    command.refuses("day_is_void", "score", "s1", "--date", days[1], "--outcomes", outcomes)
    command.clock.to(days[2], 14)
    assert command.ok(*commit, "--date", days[2])["status"] == "missed_cutoff"

    status = command.ok("status", "s1")
    assert status["chain"]["verified"] is True and status["season"]["started"] is True
    (eligibility,) = status["eligibility"]
    assert [day["state"] for day in eligibility["days"]] == ["covered", "void", "missed_cutoff"]


def _started(command) -> str:
    """A started one-day season with one committed forecast; returns the day."""
    card_file = command.file("card.json", card().to_dict())
    universe = command.file("universe.json", UNIVERSE)
    command.ok(
        "season", "register", "s1", "--card", card_file, "--universe", universe,
        "--schedule", command.file("schedule.json", schedule(1)),
    )  # fmt: skip
    command.ok("season", "start", "s1", "--card", card_file)
    settings = command.file("settings.json", SETTINGS)
    ident = command.ok("season", "contestant", "s1", "--label", "A", "--settings", settings)[
        "contestant_id"
    ]
    day = "2030-01-01"
    command.clock.to(day, 13)
    rows = [{"name": n, "forecast": float(i)} for i, n in enumerate(UNIVERSE)]
    commit = (
        "commit", "s1", "--contestant", ident, "--date", day,
        "--file", command.file("forecast.jsonl", forecast_bytes(rows)),
    )  # fmt: skip
    short = command.file("short.json", UNIVERSE[:1])
    command.refuses("universe_mismatch", *commit, "--universe", short)
    command.ok(*commit, "--universe", universe)
    return day


def test_the_cli_scores_after_a_wrong_outcome_file_and_after_an_interrupted_run(command):
    day = _started(command)
    command.clock.to(day, 21)
    rows = [{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)]
    content = forecast_bytes(rows)
    score = ("score", "s1", "--date", day)
    command.refuses(
        "outcome_invalid", *score, "--outcomes", command.file("wrong.jsonl", b"not json\n")
    )
    command.refuses("outcome_missing", *score)  # nothing was recorded
    with season_ledger.SeasonLedger.open(command.root, "s1") as ledger:
        ledger.add_outcome(day, content)  # a run that stopped before it scored
    other = command.file("other.jsonl", forecast_bytes(rows[:10]))
    command.refuses("outcome_exists", *score, "--outcomes", other)
    outcomes = command.file("outcomes.jsonl", content)
    assert len(command.ok(*score, "--outcomes", outcomes)["scores"]) == 1
    command.refuses("day_already_scored", *score, "--outcomes", outcomes)
    assert command.ok("status", "s1")["season"]["rows"]["outcomes"] == 1


def test_the_cli_runs_a_season_of_forecast_files_chosen_at_registration(command):
    card_file = command.file("card.json", card().to_dict())
    universe = command.file("universe.json", UNIVERSE)
    register = (
        "season", "register", "s1", "--card", card_file, "--universe", universe,
        "--schedule", command.file("schedule.json", schedule(1)),
    )  # fmt: skip
    chosen = ("--forecast-format", FORECAST_FILE_FORMAT)
    command.refuses("forecast_format_invalid", *register, *chosen)
    command.refuses("forecast_format_invalid", *register, "--forecast-target", TARGET)
    head = ("--forecast-target", TARGET, "--forecast-horizon", "1")
    pinned = {"format": FORECAST_FILE_FORMAT, "target": TARGET, "horizon": 1}
    assert command.ok(*register, *chosen, *head)["forecast_format"] == pinned
    command.ok("season", "start", "s1", "--card", card_file)
    settings = command.file("settings.json", SETTINGS)
    ident = command.ok("season", "contestant", "s1", "--label", "A", "--settings", settings)[
        "contestant_id"
    ]
    day = "2030-01-01"
    commit = ("commit", "s1", "--contestant", ident, "--date", day, "--universe", universe)
    command.clock.to(day, 13)
    for code, content in (
        ("forecast_format_mismatch", forecast_bytes([{"name": "N00", "forecast": 1.0}])),
        ("forecast_invalid", forecast_file(forecast_scores()[::-1])),
        ("forecast_output_unsupported", forecast_file(forecast_quantiles("N00"))),
    ):
        command.refuses(code, *commit, "--file", command.file("bad.jsonl", content))
    row = command.ok(
        *commit, "--file", command.file("good.jsonl", forecast_file(forecast_scores()))
    )
    assert (row["status"], row["covered_count"]) == ("committed", 20)
    command.clock.to(day, 21)
    score = ("score", "s1", "--date", day, "--outcomes")
    wrong = [{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)]
    command.refuses("outcome_invalid", *score, command.file("wrong.jsonl", forecast_bytes(wrong)))
    scored = command.ok(*score, command.file("outcomes.jsonl", forecast_outcomes()))
    assert scored["scores"][0]["value"] == pytest.approx(1.0) and scored["unscored"] == {}
    status = command.ok("status", "s1")
    assert status["season"]["forecast_format"] == pinned
    assert status["eligibility"][0]["eligible"] is True


def test_the_cli_status_detects_a_cut_off_ledger_from_an_earlier_head(command):
    _started(command)
    head = command.ok("status", "s1")["chain"]["head"]
    status = ("status", "s1", "--expected-head", command.file("head.json", head))
    assert command.ok(*status)["chain"]["verified"] is True
    command.refuses(
        "expected_head_invalid", "status", "s1",
        "--expected-head", command.file("bad.json", {"seq": 1}),
    )  # fmt: skip
    with sqlite3.connect(command.root / "tournament" / "s1" / "ledger.sqlite") as db:
        db.execute("DROP TRIGGER commitments_no_delete")
        db.execute("DELETE FROM commitments")
    command.ok("status", "s1")  # the shorter chain is consistent by itself
    command.refuses("ledger_tampered", *status)


def test_the_cli_fingerprints_an_adaptive_contestants_update(command):
    card_file = command.file("card.json", card().to_dict())
    command.ok(
        "season", "register", "s1", "--card", card_file,
        "--universe", command.file("universe.json", UNIVERSE),
        "--schedule", command.file("schedule.json", schedule(1)),
    )  # fmt: skip
    command.ok("season", "start", "s1", "--card", card_file)
    ident = command.ok(
        "season", "contestant", "s1", "--label", "B", "--kind", "adaptive",
        "--settings", command.file("b.json", {"model": "b"}), "--initial-state-digest", "0" * 64,
    )["contestant_id"]  # fmt: skip
    row = command.ok(
        "season", "update", "s1", "--contestant", ident, "--date", "2030-01-01",
        "--state-before", "0" * 64, "--state-after", "1" * 64, "--input-digest", "2" * 64,
    )  # fmt: skip
    assert row["kind"] == "daily_update"


def test_the_cli_refuses_a_toy_card_a_missing_season_and_bad_files(command):
    days = command.file("schedule.json", schedule(1))
    universe = command.file("universe.json", UNIVERSE)
    toy = command.file("toy.json", card(provenance="toy").to_dict())
    command.refuses(
        "toy_provenance_refused", "season", "register", "s1", "--card", toy,
        "--universe", universe, "--schedule", days,
    )  # fmt: skip
    command.refuses("season_not_found", "status", "s1")
    for name, content, code in (
        ("text.json", b"{", "file_invalid"),
        ("list.json", [], "file_invalid"),
    ):
        command.refuses(
            code, "season", "register", "s1",
            "--card", command.file(name, content),
            "--universe", universe, "--schedule", days,
        )  # fmt: skip
    absent = str(command.files / "absent.json")
    command.refuses(
        "file_unreadable", "season", "register", "s1", "--card", absent,
        "--universe", universe, "--schedule", days,
    )  # fmt: skip


def test_the_cli_refuses_when_trading_is_off_or_data_is_not_configured(command):
    (command.state / CONFIG_FILE).unlink()
    command.refuses("data_not_configured", "status", "s1")
    command.modules.clear()
    command.refuses("trading_module_disabled", "status", "s1")


def test_the_cli_offers_only_the_record_keeping_commands(command):
    for words in (["paper"], ["live"], ["order"], ["season", "retrain", "s1"]):
        with pytest.raises(SystemExit):
            command.call(*words)
    command.capsys.readouterr()
