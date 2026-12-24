"""The replay command: its report, ``--verify``, determinism and refusals."""

import argparse
import json
import os
import subprocess
import sys
from decimal import Decimal

import pytest
import trading_execution_builders  # noqa: F401 - makes the package importable

# isort: split
from tessera_trading_execution import ledger as ledger_module
from tessera_trading_execution.cli import add_parser, example_text, main

REPLAY = ["execution", "replay"]


def run(capsys, *arguments):
    code = main([*REPLAY, *arguments])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def scenario():
    return json.loads(example_text())


@pytest.fixture
def replay(capsys, tmp_path):
    def call(content, *arguments):
        path = tmp_path / "scenario.json"
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return run(capsys, "--input", str(path), *arguments)

    return call


def test_the_example_verifies_and_shows_each_outcome(capsys):
    code, out, err = run(capsys, "--example", "--verify")
    result = json.loads(out)
    assert (code, err) == (0, "")
    assert result["verification"]["passed"] is True
    assert result["authorizes_live_trading"] is False
    assert (result["mode"], result["fills"]) == ("paper", "simulated")
    assert "synthetic" in result["label"]
    assert {order["idempotency_key"]: order["status"] for order in result["orders"]} == {
        "buy-syna": "filled",
        "short-synb": "filled",
        "short-sync": "rejected",
        "too-large": "rejected",
        "buy-sync": "filled",
        "low-limit": "expired",
        "gtc-canceled": "canceled",
        "sell-syna": "filled",
        "cover-synb": "filled",
    }
    assert any(report["status"] == "partially_filled" for report in result["reports"])
    [refused] = result["refused_requests"]
    assert refused["rejection"]["code"] == "idempotency_conflict"
    # The halted bar gave nothing: the order waited for the next one.
    [fill] = [r["fill"] for r in result["reports"] if r["fill"] and r["fill"]["symbol"] == "SYNC"]
    assert fill["timestamp"] == "2030-01-02T21:00:00Z"


def test_the_output_does_not_depend_on_the_process():
    def once(seed):
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        command = [sys.executable, "-m", "tessera_trading_execution.cli", *REPLAY, "--example"]
        return subprocess.run(
            command,
            env={**environment, "PYTHONHASHSEED": seed},
            capture_output=True,
            check=True,
        ).stdout

    assert once("1") == once("2")


def test_the_example_command_prints_what_replay_reads(capsys, replay):
    assert main(["execution", "example"]) == 0
    printed = capsys.readouterr().out
    assert replay(printed)[1] == run(capsys, "--example")[1]


def test_verify_compares_an_earlier_head(capsys):
    head = json.loads(run(capsys, "--example")[1])["chain"]["head"]
    assert run(capsys, "--example", "--verify", "--expected-head", head)[0] == 0
    code, _, err = run(capsys, "--example", "--verify", "--expected-head", "0" * 64)
    assert (code, err) == (1, "verification_failed: expected_head\n")
    code, _, err = run(capsys, "--example", "--expected-head", head)
    assert code == 2 and err.startswith("input_invalid")


def test_a_broken_invariant_exits_1_only_with_verify(capsys, monkeypatch):
    apply = ledger_module.PortfolioLedger.apply

    def leaky(self, fill):
        apply(self, fill)
        self.cash += 1

    monkeypatch.setattr(ledger_module.PortfolioLedger, "apply", leaky)
    code, out, err = run(capsys, "--example", "--verify")
    assert code == 1
    assert json.loads(out)["verification"]["passed"] is False
    assert err.startswith("verification_failed: cash_conservation")
    # Without --verify the report still says so.
    code, out, _ = run(capsys, "--example")
    assert code == 0 and json.loads(out)["verification"]["passed"] is False


@pytest.mark.parametrize(
    ("mode", "code"),
    [("live", "live_mode_not_available"), ("real", "execution_mode_unknown")],
)
def test_a_live_mode_is_refused_before_anything_else(replay, mode, code):
    status, out, err = replay({**dict.fromkeys(_required(), 0), "mode": mode})
    assert (status, out) == (2, "")
    assert err.startswith(f"{code}: ")


def _required():
    return [key for key in json.loads(example_text()) if key not in ("label", "cancels", "limits")]


def test_shadow_live_is_the_same_arithmetic(replay, scenario):
    paper = json.loads(replay(scenario)[1])
    shadow = json.loads(replay({**scenario, "mode": "shadow_live"}, "--verify")[1])
    assert shadow["mode"] == "shadow_live"
    assert shadow["authorizes_live_trading"] is False
    assert shadow["reconciliation"] == paper["reconciliation"]


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.pop("bars"),
        lambda s: s.update(extra=1),
        lambda s: s.update(format="other"),
        lambda s: s.update(orders={}),
        lambda s: s.update(starting_cash=True),
        lambda s: s.update(starting_cash="1e999999999"),
        lambda s: s.update(starting_cash="-1e999999999"),
        lambda s: s.update(starting_cash="1e-999999999"),
        lambda s: s["config"].update(spread_bps="1e999999999"),
        lambda s: s["limits"].update(max_gross="1e999999999"),
        lambda s: s["symbols"][0].update(adv_usd="9" * 5000),
        lambda s: s["bars"][0].update(open="1e999999999"),
        lambda s: s.update(settlement_days=1.0),
        lambda s: s["config"].update(max_participation="2"),
        lambda s: s["orders"][0].update(quantity=1.5),
        lambda s: s["orders"][0].update(broker="x"),
        lambda s: s["bars"][0].pop("volume"),
        lambda s: s["sessions"].reverse(),
        lambda s: s["symbols"].append(s["symbols"][0]),
        lambda s: s["cancels"][0].update(timestamp="noon"),
    ],
)
def test_a_bad_scenario_is_refused_with_a_code(replay, scenario, change):
    change(scenario)
    status, out, err = replay(scenario)
    assert (status, out) == (2, "")
    assert err.startswith("input_invalid: ") and "Traceback" not in err


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "{",
        '{"mode": NaN}',
        '{"mode": Infinity}',
        '{"mode": 1e999999999}',
        '{"mode": 0e-999999999}',
        '{"mode": "paper", "starting_cash": "1e999999999"}',
        '{"mode": "paper", "mode": "live"}',
    ],
)
def test_bad_json_is_refused_with_a_code(replay, content):
    status, out, err = replay(content)
    assert (status, out) == (2, "")
    assert err.startswith("input_invalid: ")


def test_arithmetic_out_of_range_is_refused_not_raised(capsys, monkeypatch):
    def overflow(self, fill):
        return Decimal("1e999999") * Decimal("1e999999")

    monkeypatch.setattr(ledger_module.PortfolioLedger, "apply", overflow)
    assert run(capsys, "--example") == (2, "", "input_invalid: a number is out of range\n")


def test_a_replay_reports_a_cancel_no_bar_has_settled(replay, scenario):
    """The clock stops while a bar may be running, so the order is still open and says why."""
    scenario["end"] = "2030-01-03T16:00:00Z"
    for name, time in (("bars", "end"), ("orders", "submitted_at")):
        scenario[name] = [row for row in scenario[name] if row[time] <= scenario["end"]]
    result = json.loads(replay(scenario, "--verify")[1])
    [pending] = result["pending_cancels"]
    [order] = [o for o in result["orders"] if o["idempotency_key"] == "gtc-canceled"]
    assert (pending["order_id"], pending["requested_at"]) == (order["order_id"], scenario["end"])
    assert order["status"] == "accepted"


def test_a_missing_file_is_refused(capsys, tmp_path):
    status, _, err = run(capsys, "--input", str(tmp_path / "absent.json"))
    assert status == 2 and err.startswith("input_invalid: ")


def test_mounted_in_core_it_needs_the_module_enabled(capsys, tmp_path):
    pytest.importorskip("tessera_control")
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(
        ["execution", "--state-dir", str(tmp_path), "replay", "--example"]
    )
    assert arguments.handler(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("trading_module_disabled: ")
