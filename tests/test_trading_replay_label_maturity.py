"""Replay event order, label maturity and the sealed window. All data is synthetic."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-replay" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from tessera_trading_replay import cli, rules  # noqa: E402
from tessera_trading_replay.ledger import ReplayLedger  # noqa: E402
from tessera_trading_replay.records import ReplayRefused, refuse_sealed_dates  # noqa: E402
from tessera_trading_replay.schedule import Step, planned_days, run_replay  # noqa: E402

DAYS = ["2005-01-03", "2005-01-04", "2005-01-05", "2005-01-06", "2005-01-07"]
STEPS = [Step(DAYS[i], DAYS[i + 2]) for i in range(3)]  # two-day labels


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


PAIRING = {name: _hex(name) for name in ("architecture", "data", "seeds")}


def _ledger(tmp_path) -> ReplayLedger:
    ledger = ReplayLedger.create(tmp_path / "ledger.jsonl", data_label="synthetic")
    rule = rules.DSimVersusDRec(
        candidate="D-sim",
        comparator="D-rec",
        alpha=0.05,
        dm_horizon=1,
        minimum_days=3,
        nominal_coverage=0.9,
        coverage_tolerance=0.0,
    )
    rules.pin(ledger, rule)
    return ledger


def _started(tmp_path) -> tuple[ReplayLedger, str]:
    ledger = _ledger(tmp_path)
    run_id = ledger.start_run(
        contestant="D-sim",
        settings={"rate": 0.1},
        pairing={**PAIRING, "schedule": _hex("schedule")},
        weights_digest=_hex("w0"),
    )
    return ledger, run_id


def _kinds(path: Path) -> list[str]:
    return [json.loads(line)["kind"] for line in path.read_text().splitlines()]


def _replay(ledger, **changes):
    arguments = {
        "contestant": "D-sim",
        "settings": {"rate": 0.1},
        "pairing": PAIRING,
        "initial_weights_digest": _hex("w0"),
        "steps": STEPS,
        "predict": lambda day: {"value": 1.0},
        "outcome": lambda day: 2.0,
        "score": lambda prediction, outcome: {"loss": outcome - prediction["value"]},
        "update": None,
        **changes,
    }
    return run_replay(ledger, **arguments)


def _refused(code: str):
    return pytest.raises(ReplayRefused, match=f"^{code}:")


def test_a_day_predicts_before_the_labels_closing_on_it_mature():
    assert planned_days(STEPS) == [
        {"day": DAYS[0], "predict": True, "mature": []},
        {"day": DAYS[1], "predict": True, "mature": []},
        {"day": DAYS[2], "predict": True, "mature": [DAYS[0]]},
        {"day": DAYS[3], "predict": False, "mature": [DAYS[1]]},
        {"day": DAYS[4], "predict": False, "mature": [DAYS[2]]},
    ]


def test_run_replay_keeps_the_order_and_versions_the_weights(tmp_path):
    ledger = _ledger(tmp_path)
    seen = []

    def outcome(day):
        # The prediction is already on disk when its outcome is first looked up.
        entries = [json.loads(line) for line in ledger.path.read_text().splitlines()]
        assert any(e["kind"] == "predicted" and e["body"]["day"] == day for e in entries)
        return 2.0

    def update(day, matured):
        seen.append((day, [record["decision_day"] for record in matured]))
        assert matured[0]["scores"] == {"loss": 1.0}
        weights = {record["decision_day"]: 1.0 for record in matured}
        return {"weights_digest": _hex(day), "sample_weights": weights}

    run_id = _replay(ledger, outcome=outcome, update=update)
    ledger.finish_run(run_id)
    assert seen == [(DAYS[2], [DAYS[0]]), (DAYS[3], [DAYS[1]]), (DAYS[4], [DAYS[2]])]
    closing = ["matured", "scored", "updated"]
    expected = ["predicted"] * 3 + closing * 3 + ["run_finished"]
    assert _kinds(ledger.path)[3:] == expected
    run = ledger.run(run_id)
    assert run.updates == 3 and run.weights_digest == _hex(DAYS[4])


def test_an_update_naming_an_unmatured_label_is_refused(tmp_path):
    ledger = _ledger(tmp_path)

    def greedy(day, matured):
        return {"weights_digest": _hex(day), "sample_weights": {DAYS[0]: 1.0, DAYS[1]: 1.0}}

    with _refused("unmatured_label_refused"):
        _replay(ledger, update=greedy)
    assert "updated" not in _kinds(ledger.path)


def test_each_step_out_of_order_is_refused(tmp_path):
    ledger, run_id = _started(tmp_path)
    with _refused("prediction_not_fingerprinted"):
        ledger.mature(run_id, DAYS[2], DAYS[0], 2.0)
    ledger.predict(run_id, DAYS[0], DAYS[2], 1.0)
    with _refused("already_predicted"):
        ledger.predict(run_id, DAYS[0], DAYS[2], 9.0)
    with _refused("label_window_open"):
        ledger.mature(run_id, DAYS[1], DAYS[0], 2.0)
    with _refused("label_not_matured"):
        ledger.score(run_id, DAYS[2], DAYS[0], {"loss": 1.0})
    ledger.mature(run_id, DAYS[2], DAYS[0], 2.0)
    with _refused("event_out_of_order"):
        ledger.predict(run_id, DAYS[2], DAYS[3], 1.0)
    with _refused("label_not_scored"):
        ledger.update(run_id, DAYS[2], weights_digest=_hex("w1"), sample_weights={DAYS[0]: 1.0})
    ledger.score(run_id, DAYS[2], DAYS[0], {"loss": 1.0})
    with _refused("event_out_of_order"):
        ledger.predict(run_id, DAYS[1], DAYS[3], 1.0)
    # Refused events left nothing behind.
    assert _kinds(ledger.path)[3:] == ["predicted", "matured", "scored"]
    assert ReplayLedger.open(ledger.path).head == ledger.head


def test_a_prediction_changed_after_fingerprinting_is_scored_as_it_was(tmp_path):
    ledger = _ledger(tmp_path)
    shared = {"value": 1.0}

    def outcome(day):
        shared["value"] = 2.0  # a contestant peeking and fixing its answer
        return 2.0

    run_id = _replay(ledger, steps=STEPS[:1], predict=lambda day: shared, outcome=outcome)
    assert ledger.run(run_id).scores == {DAYS[0]: {"loss": 1.0}}


def test_a_run_cannot_drop_a_day(tmp_path):
    ledger, run_id = _started(tmp_path)
    ledger.predict(run_id, DAYS[0], DAYS[2], 1.0)
    with _refused("run_incomplete"):
        ledger.finish_run(run_id)


@pytest.mark.parametrize(
    ("decision", "closes", "code"),
    [
        ("2023-01-03", "2023-01-04", "sealed_window_refused"),
        ("2022-12-30", "2023-01-03", "sealed_window_refused"),
        ("2004-12-31", "2005-01-03", "before_replay_window"),
        ("2005-01-03", "2005-01-03", "label_window_invalid"),
        ("2005-02-30", "2005-03-03", "invalid_date"),
        ("20050103", "2005-01-04", "invalid_date"),
    ],
)
def test_schedule_dates_stay_inside_the_replay_window(decision, closes, code):
    with _refused(code):
        Step(decision, closes)


def test_the_window_bounds_are_inclusive():
    Step("2005-01-01", "2005-01-02")
    Step("2022-12-30", "2022-12-31")


@pytest.mark.parametrize(
    "value",
    [
        {"train_end": "2023-01-01"},
        {"nested": [{"2024-05-06": 1}]},
        "cut as of 2023-06-01T00:00:00Z",
        "run_20230105",
        "2023/1/5",
    ],
)
def test_a_sealed_date_is_refused_wherever_it_is_written(tmp_path, value):
    with _refused("sealed_window_refused"):
        refuse_sealed_dates(value, "value")
    ledger, run_id = _started(tmp_path)
    before = ledger.head
    with _refused("sealed_window_refused"):
        ledger.predict(run_id, DAYS[0], DAYS[1], value)
    with _refused("sealed_window_refused"):
        ledger.start_run(
            contestant="D-sim",
            settings={"note": value},
            pairing={**PAIRING, "schedule": _hex("schedule")},
            weights_digest=_hex("w0"),
        )
    assert ledger.head == before


def test_digests_and_earlier_history_are_not_sealed_dates():
    refuse_sealed_dates({"digest": "20230105" + "a" * 56, "history_from": "1999-01-04"}, "value")


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_values_are_refused(tmp_path, value):
    ledger, run_id = _started(tmp_path)
    with _refused("not_canonical_json"):
        ledger.predict(run_id, DAYS[0], DAYS[1], value)
    ledger.predict(run_id, DAYS[0], DAYS[1], 1.0)
    ledger.mature(run_id, DAYS[1], DAYS[0], 1.0)
    with _refused("not_canonical_json"):
        ledger.score(run_id, DAYS[1], DAYS[0], {"loss": value})


def test_schedule_command_prints_the_order_and_refuses_a_sealed_day(tmp_path, capsys):
    path = tmp_path / "steps.json"
    argv = ["replay", "schedule", "--data-label", "synthetic", "--input", str(path)]
    path.write_text(json.dumps({"steps": [vars(step) for step in STEPS]}))
    assert cli.main(argv) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["days"] == planned_days(STEPS)
    assert output["synthetic"] is True and output["promotes"] == "nothing"

    sealed = {"decision_day": "2022-12-30", "label_closes": "2023-01-03"}
    path.write_text(json.dumps({"steps": [sealed]}))
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("sealed_window_refused:") and captured.out == ""
