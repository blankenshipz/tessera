"""``tessera trading strategy paper``: S22's paper executor on the strategy's clock and tape.

Synthetic plans, prices and gate records. Nothing is sent anywhere: sockets are blocked.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _source in sorted(_PACKAGES.glob("tessera-trading*/src")):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

import tessera_trading_book as book  # noqa: E402
from tessera_trading_strategy import StrategyError, cli, paper_adapter  # noqa: E402
from tessera_trading_strategy.book_step import SessionForecast, run_book  # noqa: E402
from tessera_trading_strategy.price_tape import OpenTape  # noqa: E402
from tessera_trading_tournament import capital_boundary  # noqa: E402
from test_trading_capital_boundary import VERSION, Records  # noqa: E402

# A Friday, a weekend, then three more sessions.
SESSIONS = ("2022-03-11", "2022-03-14", "2022-03-15", "2022-03-16")
DECIDED, FILL = SESSIONS[:2]
TAPE = {
    "A": dict(zip(SESSIONS, (1.0, 1.1, 1.21, 0.605), strict=True)),
    "B": dict(zip(SESSIONS, (1.0, 1.0, 1.0, 1.0), strict=True)),
}
MODEL = {name: getattr(VERSION, name) for name in VERSION.__dataclass_fields__}


def _book_plans() -> list:
    """The real book's plans: A for the first fill, B for the second."""
    market = book.MarketInputs(dollar_volume={"A": 1e6, "B": 1e6})
    forecasts = [
        SessionForecast(day, f"{day}T21:00:00Z", {n: float(n == best) for n in "AB"})
        for day, best in zip(SESSIONS, "AB", strict=False)
    ]
    config = book.PlannerConfig(
        cost_bps_per_side=10, rank_buffer=book.RankBufferConfig(0.5, 0.5), band_weight=0.0
    )
    markets = dict.fromkeys(SESSIONS, market)
    run = run_book(SESSIONS, forecasts, TAPE, markets, config, book.BookLimits())
    return [record.plan for record in run.result.records if record.plan is not None][:2]


PLANS = _book_plans()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_arguments, **_keywords):
        raise AssertionError("paper trading opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path, 20_000)


def _config(tmp_path, cap) -> Path:
    path = tmp_path / "operator.json"
    path.write_text(json.dumps({"capital_cap": cap, "kill_switch_file": str(tmp_path / "KILL")}))
    return path


def _request(config, **changes) -> dict:
    return {
        "forecast_session": DECIDED,
        "notional": 15_000.0,
        "model_version": MODEL,
        "operator_config": config,
        "records": Records(),
        **changes,
    }


def _execute(config, plan=None, **changes) -> dict:
    market = {"book": paper_adapter.starting_book(10_000.0), "tape": TAPE}
    return paper_adapter.execute(plan or PLANS[0], **_request(config, **(market | changes)))


def _refused(code, call, *args, **kwargs) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code
    return caught.value.detail


# -- the clock -----------------------------------------------------------------------------------


def test_the_decision_date_is_the_forecast_session_and_the_fill_is_the_next_open(
    config, monkeypatch
):
    assert PLANS[0].decision_date == FILL  # what S21 calls it, and S22 would refuse
    seen = []
    real = capital_boundary.execute_plan
    monkeypatch.setattr(
        capital_boundary,
        "execute_plan",
        lambda plan, **market: seen.append((plan, market)) or real(plan, **market),
    )
    done = _execute(config)
    ((plan, market),) = seen
    assert plan["decision_date"] == DECIDED and plan["plan_id"] == PLANS[0].plan_digest
    assert market["opens"]["A"].price == TAPE["A"][FILL]
    assert market["opens"]["A"].session == FILL
    assert market["decision_prices"]["A"] == TAPE["A"][DECIDED]
    assert done["execution"]["session"] == done["fill_session"] == FILL
    assert done["evidence_class"] == "live_paper_descriptive"


def test_the_fill_session_skips_weekends_and_holidays():
    assert paper_adapter.fill_session("2022-04-14") == "2022-04-18"  # Good Friday
    _refused("non_session_row", paper_adapter.fill_session, "2022-04-15")
    _refused("out_of_calendar_range", paper_adapter.fill_session, "2028-12-29")
    _refused("out_of_calendar_range", paper_adapter.fill_session, "2030-01-02")
    _refused("paper_input_invalid", paper_adapter.fill_session, "20220414")


def test_a_plan_for_another_period_or_a_late_forecast_is_refused(config):
    # Naming the fill session as the forecast's is the mistake S21's decision_date invites.
    _refused("plan_period_mismatch", _execute, config, forecast_session=FILL)
    plain = {"plan_id": "p", "target_weights": {"A": 1.0}, "cost_model": {"bps_per_side": 10}}
    assert _execute(config, plain | {"decision_date": DECIDED})["fill_session"] == FILL
    _refused("plan_period_mismatch", _execute, config, plain | {"decision_date": FILL})
    late = PLANS[0].to_dict() | {"as_of": f"{FILL}T13:30:00Z"}
    _refused("forecast_not_before_fill", _execute, config, late)


# -- the limits ----------------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [{"capital_cap": 1e9}, {"notes": [{"max_capital_usd": 1}]}])
def test_a_cap_in_the_plan_is_refused(config, extra):
    plan = PLANS[0].to_dict() | extra
    _refused("capital_cap_not_operator", _execute, config, plan)
    _refused("capital_cap_not_operator", paper_adapter.authorise, plan, **_request(config))


def test_the_cap_is_the_operator_configs(tmp_path):
    config = _config(tmp_path, 15_000)
    assert paper_adapter.authorise(PLANS[0], **_request(config))["capital_cap"] == 15_000.0
    assert _execute(config)["authorization"]["capital_cap"] == 15_000.0
    config = _config(tmp_path, 14_999)
    _refused("capital_cap_exceeded", paper_adapter.authorise, PLANS[0], **_request(config))
    _refused("capital_cap_exceeded", _execute, config)


def test_live_evidence_is_refused(config):
    _refused("live_evidence_refused", _execute, config, evidence_class="live")
    live = PLANS[0].to_dict() | {"evidence_class": "live"}
    _refused("live_evidence_refused", _execute, config, live)
    request = _request(config, evidence_class="live")
    _refused("live_evidence_refused", paper_adapter.authorise, PLANS[0], **request)
    done = _execute(config)
    limits = {"scores": {}, "universe": ["A"], "max_drawdown": 0.1, "min_covered_share": 0.5}
    marked = [done | {"evidence_class": "live"}]
    _refused("live_evidence_refused", paper_adapter.monitor, marked, **limits)
    _refused("evidence_class_invalid", _execute, config, evidence_class="gate")


def test_execute_checks_the_gates_and_the_kill_switch_itself(config, tmp_path):
    records = Records()
    records.scores["score"]["result"] = {"kill": {"fired": True}, "detects_edge": True}
    _refused("research_gate_not_passed", _execute, config, records=records)
    (tmp_path / "KILL").touch()
    _refused("kill_switch_engaged", _execute, config)


def test_without_the_tournament_package_paper_is_refused(config, monkeypatch):
    for name in [n for n in sys.modules if n.split(".")[0] == "tessera_trading_tournament"]:
        monkeypatch.delitem(sys.modules, name)

    class Absent:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] == "tessera_trading_tournament":
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    monkeypatch.setattr(sys, "meta_path", [Absent(), *sys.meta_path])
    _refused("optional_package_absent", _execute, config)


# -- the book and the tape -----------------------------------------------------------------------


def test_the_next_step_earns_the_tapes_move_and_a_rebased_tape_is_refused(config):
    first = _execute(config)
    after = first["book_after"]
    second = {"forecast_session": FILL, "book": after}
    done = _execute(config, PLANS[1], **second)
    # A rose from 1.10 to 1.21 on the tape between the two opens.
    invested = after["positions"]["A"] * 1.1
    assert done["execution"]["nav_before"] == pytest.approx(invested * 1.1 + after["cash"])
    assert done["book_before"] == after

    rebased = TAPE | {"A": {day: value * 2 for day, value in TAPE["A"].items()}}
    _refused("tape_rebased", _execute, config, PLANS[1], **second, tape=rebased)
    _refused("book_not_before_fill", _execute, config, book=after)


def test_a_step_with_nothing_held_or_planned_is_refused_unless_allowed(config):
    empty = {**PLANS[0].to_dict(), "target_weights": {}}
    _refused("not_next_open", _execute, config, empty)
    done = _execute(config, empty, allow_empty=True)
    assert done["execution"]["orders"] == [] and done["book_after"]["cash"] == 10_000.0
    assert done["book_after"]["session"] == done["fill_session"]
    assert _execute(config, allow_empty=True) == _execute(config)


def test_a_name_without_an_open_at_the_fill_is_refused(config):
    tape = TAPE | {"A": {DECIDED: 1.0}}
    _refused("price_missing", _execute, config, tape=tape)


# -- the command line ----------------------------------------------------------------------------


class Command:
    def __init__(self, root: Path, config: Path) -> None:
        self.root = root
        (root / "header").write_text("Authorization: Bearer synthetic-secret\n")
        (root / "header").chmod(0o600)
        self.common = ["--model-version", self.file("model", MODEL), "--notional", "15000"]
        self.common += ["--operator-config", config, "--owner-header", root / "header"]
        paper_adapter.write_open_tape(OpenTape(TAPE, (), None), root / "tape.json")

    def file(self, name, content) -> Path:
        path = self.root / f"{name}.json"
        path.write_text(json.dumps(content))
        return path

    def __call__(self, action, *words) -> int:
        words = ["strategy", "--state-dir", self.root, "paper", action, *words]
        return cli.main([str(word) for word in words])

    def trade(self, action, index, *words) -> int:
        plan = self.file(f"plan{index}", PLANS[index].to_dict())
        session = ["--forecast-session", SESSIONS[index]]
        return self(action, "--plan", plan, *session, *self.common, *words)


@pytest.fixture
def command(tmp_path, config, monkeypatch):
    opened = []

    def core_records(state_dir, token):
        opened.append((state_dir, token))
        return Records()

    monkeypatch.setattr(capital_boundary, "CoreRecords", core_records)
    monkeypatch.setattr(cli, "_module_problem", lambda state_dir: None)
    made = Command(tmp_path, config)
    made.opened = opened
    return made


def test_the_commands_authorise_execute_and_monitor(command, capsys):
    assert command.trade("authorise", 0) == 0
    assert json.loads(capsys.readouterr().out)["allowed"] is True
    assert command.opened == [(command.root, "synthetic-secret")]

    tape = ("--tape", command.root / "tape.json")
    assert command.trade("execute", 0, *tape, "--cash", 10_000) == 0
    first = command.file("first", json.loads(capsys.readouterr().out))
    assert command.trade("execute", 1, *tape, "--previous", first) == 0
    second = command.file("second", json.loads(capsys.readouterr().out))

    limits = ["--universe", command.file("universe", ["A", "B"])]
    limits += ["--max-drawdown", 0.2, "--min-covered-share", 0.9]
    chain = ["--execution", first, "--execution", second]
    good = ["--scores", command.file("good", {"A": 1.0, "B": 0.0})]
    assert command("monitor", *chain, *good, *limits) == 0
    seen = json.loads(capsys.readouterr().out)
    assert (seen["action"], seen["covered_share"], len(seen["equity"])) == ("continue", 1.0, 3)

    thin = ["--scores", command.file("thin", {"A": 1.0})]
    assert command("monitor", *chain, *thin, *limits) == 0
    seen = json.loads(capsys.readouterr().out)
    assert (seen["action"], seen["fired"]) == ("rollback", ["coverage_collapse"])

    backwards = ["--execution", second, "--execution", first]
    assert command("monitor", *backwards, *good, *limits) == 2
    assert capsys.readouterr().err.startswith("paper_chain_broken: ")


def test_the_commands_refuse_with_a_code(command, capsys):
    assert command.trade("authorise", 0, "--evidence-class", "live") == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("live_evidence_refused: ") and captured.out == ""
    with pytest.raises(SystemExit):
        command.trade("authorise", 0, "--capital-cap", 1e9)


def test_paper_needs_an_enabled_instance_even_standalone(command, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_module_problem", lambda state_dir: "not enabled")
    plan = command.file("plan", PLANS[0].to_dict())
    words = ["--plan", plan, "--forecast-session", DECIDED, *command.common]
    assert cli.main(["strategy", "paper", "authorise", *map(str, words)]) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled: ")
    assert command.opened == []


def test_a_credential_core_does_not_know_is_refused_without_showing_it(tmp_path):
    header = tmp_path / "header"
    header.write_text("Authorization: Bearer synthetic-secret\n")
    header.chmod(0o600)
    detail = _refused(
        "core_records_unavailable", paper_adapter.open_core_records, tmp_path / "none", header
    )
    assert "synthetic-secret" not in detail
