"""The C-versus-A and D-sim-versus-D-rec replay rules, on synthetic scores only."""

from __future__ import annotations

import hashlib
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-replay" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from tessera_trading_replay import cli, rules  # noqa: E402
from tessera_trading_replay.ledger import ReplayLedger  # noqa: E402
from tessera_trading_replay.records import ReplayRefused  # noqa: E402
from tessera_trading_replay.schedule import Step, run_replay  # noqa: E402

COUNT = 120
DAYS = [(date(2005, 1, 3) + timedelta(days=i)).isoformat() for i in range(COUNT + 1)]
STEPS = [Step(day, closes) for day, closes in zip(DAYS, DAYS[1:], strict=False)]
C_RULE = rules.CVersusA(
    candidate="C",
    comparator="A",
    alpha=0.05,
    dm_horizon=1,
    minimum_days=100,
    crps_margin=0.02,
    qlike_margin=0.02,
    tail_alpha=0.05,
    minimum_tail_days=10,
    turnover_tolerance=0.0,
    drawdown_tolerance=0.0,
)
D_RULE = rules.DSimVersusDRec(
    candidate="D-sim",
    comparator="D-rec",
    alpha=0.05,
    dm_horizon=1,
    minimum_days=100,
    nominal_coverage=0.9,
    coverage_tolerance=0.02,
)
BOOK = {"turnover": 3.0, "max_drawdown": 0.1}


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _refused(code: str):
    return pytest.raises(ReplayRefused, match=f"^{code}:")


def _c_scores(*, crps=0.0, qlike=0.0, tail=0.0, seed=0) -> list[dict[str, float]]:
    """Shared day effects plus this arm's average shift and a little noise of its own."""
    shared, own = random.Random(1), random.Random(seed)
    rows = []
    for index in range(COUNT):
        level = 1.0 + shared.gauss(0.0, 0.1)
        rows.append(
            {
                "crps": level + crps + own.gauss(0.0, 0.01),
                "qlike": level + qlike + own.gauss(0.0, 0.01),
                "tw_crps": level + tail + own.gauss(0.0, 0.01),
                "tail_day": 1.0 if index % 6 == 0 else 0.0,
            }
        )
    return rows


def _ess_drop(index: int) -> float:
    return (index * 37 % COUNT) / COUNT  # each value once, so the top third is exact


def _d_scores(*, crps=0.0, high_shift_coverage=0.9, seed=0) -> list[dict[str, float]]:
    shared, own = random.Random(2), random.Random(seed)
    rows = []
    for index in range(COUNT):
        level = 1.0 + shared.gauss(0.0, 0.1)
        high = _ess_drop(index) >= 2 / 3
        rows.append(
            {
                "crps_volatility": level + crps + own.gauss(0.0, 0.01),
                "crps_returns": level + crps + own.gauss(0.0, 0.01),
                "covered": high_shift_coverage if high else 0.9,
                "ess_drop": _ess_drop(index),
            }
        )
    return rows


def _add_run(ledger, contestant, rows, *, book=None, steps=STEPS, **pairing) -> str:
    by_day = {step.decision_day: row for step, row in zip(steps, rows, strict=False)}
    digests = {name: _hex(name) for name in ("architecture", "data", "seeds")}
    run_id = run_replay(
        ledger,
        contestant=contestant,
        settings={"arm": contestant},
        pairing={**digests, **pairing},
        initial_weights_digest=_hex("w0"),
        steps=steps,
        predict=lambda day: {"day": day},
        outcome=lambda day: 0.0,
        score=lambda prediction, outcome: by_day[prediction["day"]],
        update=None,
    )
    ledger.finish_run(run_id, book=book)
    return run_id


def _ledger(tmp_path) -> ReplayLedger:
    ledger = ReplayLedger.create(tmp_path / "ledger.jsonl", data_label="synthetic")
    rules.pin(ledger, C_RULE)
    rules.pin(ledger, D_RULE)
    return ledger


def _c_vs_a(tmp_path, *, book=BOOK, shift_benchmark_verdict=None, **shifts) -> dict:
    ledger = _ledger(tmp_path)
    comparator = _add_run(ledger, "A", _c_scores(seed=10), book=BOOK)
    candidate = _add_run(ledger, "C", _c_scores(seed=11, **shifts), book=book)
    return rules.evaluate(
        ledger,
        C_RULE,
        candidate_run=candidate,
        comparator_run=comparator,
        shift_benchmark_verdict=shift_benchmark_verdict,
    )


def _d_pair(tmp_path, *, rec_coverage=0.9, **shifts) -> dict:
    ledger = _ledger(tmp_path)
    comparator = _add_run(ledger, "D-rec", _d_scores(seed=20, high_shift_coverage=rec_coverage))
    candidate = _add_run(ledger, "D-sim", _d_scores(seed=21, **shifts))
    return rules.evaluate(ledger, D_RULE, candidate_run=candidate, comparator_run=comparator)


def _failed(result: dict) -> list[str]:
    return [check["name"] for check in result["checks"] if not check["passed"]]


def test_c_is_admitted_and_nothing_is_promoted(tmp_path):
    result = _c_vs_a(tmp_path, tail=-0.05)
    assert _failed(result) == []
    assert result["verdict"] == "admitted_to_season"
    assert result["promotes"] == "nothing" and result["is_gate_verdict"] is False
    assert result["synthetic"] is True and "Synthetic data" in result["notice"]
    assert result["attempts"]["total"] == 2
    assert "promoted" not in json.dumps(result)
    ledger = ReplayLedger.open(tmp_path / "ledger.jsonl")
    assert ledger.head == result["ledger_head"]


@pytest.mark.parametrize(
    ("shifts", "failed"),
    [
        ({"tail": -0.05, "crps": 0.05}, ["crps_not_worse"]),
        ({"tail": -0.05, "qlike": 0.05}, ["qlike_not_worse"]),
        ({"tail": 0.05}, ["tail_tw_crps_better"]),
        ({"tail": -0.05, "book": {"turnover": 3.01, "max_drawdown": 0.1}}, ["turnover_no_rise"]),
        (
            {"tail": -0.05, "book": {"turnover": 3.0, "max_drawdown": 0.11}},
            ["max_drawdown_no_rise"],
        ),
    ],
)
def test_c_fails_on_each_condition_alone(tmp_path, shifts, failed):
    result = _c_vs_a(tmp_path, **shifts)
    assert _failed(result) == failed
    assert result["verdict"] == "not_admitted"


def test_identical_scores_are_not_worse_but_not_better(tmp_path):
    ledger = _ledger(tmp_path)
    rows = _c_scores(seed=10)
    comparator = _add_run(ledger, "A", rows, book=BOOK)
    candidate = _add_run(ledger, "C", rows, book=BOOK)
    result = rules.evaluate(ledger, C_RULE, candidate_run=candidate, comparator_run=comparator)
    assert _failed(result) == ["tail_tw_crps_better"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"book": None}, "book_metrics_missing"),
        ({"seeds": _hex("other seeds")}, "runs_not_paired"),
        ({"architecture": _hex("other architecture")}, "runs_not_paired"),
        ({"steps": STEPS[:110]}, "runs_not_paired"),
    ],
)
def test_c_and_a_must_be_a_complete_pair(tmp_path, changes, code):
    ledger = _ledger(tmp_path)
    comparator = _add_run(ledger, "A", _c_scores(seed=10), book=BOOK)
    candidate = _add_run(ledger, "C", _c_scores(seed=11), **{"book": BOOK, **changes})
    with _refused(code):
        rules.evaluate(ledger, C_RULE, candidate_run=candidate, comparator_run=comparator)


def test_the_rule_names_who_is_compared_and_for_how_long(tmp_path):
    ledger = _ledger(tmp_path)
    first = _add_run(ledger, "A", _c_scores(seed=10), book=BOOK)
    second = _add_run(ledger, "C", _c_scores(seed=11), book=BOOK)
    with _refused("wrong_contestants"):
        rules.evaluate(ledger, C_RULE, candidate_run=first, comparator_run=second)
    short = [
        _add_run(ledger, name, _c_scores(seed=12), book=BOOK, steps=STEPS[:50])
        for name in ("C", "A")
    ]
    with _refused("too_few_days"):
        rules.evaluate(ledger, C_RULE, candidate_run=short[0], comparator_run=short[1])


def test_a_cut_contestant_never_comes_back(tmp_path):
    verdict = {"contestant": "C", "verdict": "cut"}
    result = _c_vs_a(tmp_path, tail=-0.05, shift_benchmark_verdict=verdict)
    assert _failed(result) == ["not_cut_by_shift_benchmark"]
    assert result["verdict"] == "not_admitted" and result["shift_benchmark_verdict"] == "cut"

    # Reopened, with the verdict left out or replaced by a kinder one.
    ledger = ReplayLedger.open(tmp_path / "ledger.jsonl")
    for later in (None, {"contestant": "C", "verdict": "survives"}):
        again = rules.evaluate(
            ledger,
            C_RULE,
            candidate_run="run-2",
            comparator_run="run-1",
            shift_benchmark_verdict=later,
        )
        assert again["verdict"] == "not_admitted" and again["shift_benchmark_verdict"] == "cut"


def test_a_survivor_is_judged_on_its_replay(tmp_path):
    verdict = {"contestant": "C", "verdict": "survives", "format": "synthetic"}
    assert (
        _c_vs_a(tmp_path, tail=0.05, shift_benchmark_verdict=verdict)["verdict"] == "not_admitted"
    )


@pytest.mark.parametrize(
    "verdict",
    [
        {"contestant": "B", "verdict": "cut"},
        {"contestant": "C", "verdict": "pass"},
        {"contestant": "C"},
        "cut",
    ],
)
def test_an_unreadable_shift_benchmark_verdict_is_refused(tmp_path, verdict):
    with _refused("shift_benchmark_verdict_invalid"):
        _c_vs_a(tmp_path, tail=-0.05, shift_benchmark_verdict=verdict)


def test_d_sim_is_admitted_when_it_beats_d_rec(tmp_path):
    result = _d_pair(tmp_path, crps=-0.05)
    assert _failed(result) == [] and result["verdict"] == "admitted_to_season"
    coverage = next(c for c in result["checks"] if c["name"] == "high_shift_coverage_no_worse")
    assert coverage["days"] == COUNT // 3


@pytest.mark.parametrize(
    ("shifts", "failed"),
    [
        ({"crps": 0.05}, ["crps_volatility_better", "crps_returns_better"]),
        ({"crps": -0.05, "high_shift_coverage": 0.8}, ["high_shift_coverage_no_worse"]),
        ({"crps": -0.05, "high_shift_coverage": 0.89}, []),  # inside the tolerance
        ({"crps": -0.05, "high_shift_coverage": 1.0}, []),  # too wide is a CRPS matter
        ({"crps": -0.05, "high_shift_coverage": 0.8, "rec_coverage": 0.7}, []),
    ],
)
def test_d_sim_conditions(tmp_path, shifts, failed):
    assert _failed(_d_pair(tmp_path, **shifts)) == failed


def test_high_shift_days_are_the_top_third_with_ties_to_the_earlier_day():
    drops = {"2005-01-03": 0.5, "2005-01-04": 0.5, "2005-01-05": 0.9, "2005-01-06": 0.1}
    drops |= {"2005-01-07": 0.0, "2005-01-10": 0.2, "2005-01-11": 0.3}
    assert rules.high_shift_days(drops) == ["2005-01-03", "2005-01-05"]


def test_the_rules_command_records_its_result(tmp_path, capsys):
    ledger = _ledger(tmp_path)
    _add_run(ledger, "A", _c_scores(seed=10), book=BOOK)
    _add_run(ledger, "C", _c_scores(seed=11, tail=-0.05), book=BOOK)
    path = tmp_path / "compare.json"
    request = {
        "rule": C_RULE.to_dict(),
        "candidate_run": "run-2",
        "comparator_run": "run-1",
        "shift_benchmark_verdict": {"contestant": "C", "verdict": "survives"},
    }
    path.write_text(json.dumps(request))
    argv = ["replay", "rules", "--ledger", str(ledger.path), "--input", str(path)]
    assert cli.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == "admitted_to_season"
    last = json.loads(ledger.path.read_text().splitlines()[-1])
    assert last["kind"] == "evaluated"
    assert last["body"]["result_digest"] == result["result_digest"]
