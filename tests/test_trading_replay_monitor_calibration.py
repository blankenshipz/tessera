"""Clip, minimum detectable edge, power and the rollback threshold, and their card export.

Every number is generated. One test labels its ledger ``real`` with a made-up plan digest, only to
reach the ``replay`` provenance branch; it is evidence of nothing.
"""

from __future__ import annotations

import hashlib
import json
import random
import statistics
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-replay" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from tessera_trading_replay import calibrate as calibration  # noqa: E402
from tessera_trading_replay import cli, rules  # noqa: E402
from tessera_trading_replay.card_inputs import card_inputs  # noqa: E402
from tessera_trading_replay.ledger import ReplayLedger  # noqa: E402
from tessera_trading_replay.records import ReplayRefused, digest_of, labelled  # noqa: E402
from tessera_trading_replay.schedule import Step, run_replay  # noqa: E402

COUNT = 400  # twenty separate seasons of twenty days
SETTINGS = calibration.CalibrationSettings(
    test="one_sided_hac_pocock",
    look_sizes=(250,),
    alpha_slice=0.05,
    target_power=0.8,
    power_at_edge=0.16,
    clip_level=4.0,
    hac_lags=0,
    season_length=20,
    resampled_seasons=None,
    resample_seed=0,
    target_false_alarm_rate=0.05,
    cusum_allowance=0.5,
)
CARD = {
    "question": "Does C beat A over a season?",
    "universe": "synthetic names",
    "daily_statistic": "A loss minus C loss",
    "mid_test_event_rules": "none",
    "void_day_rule": "a day with no labels is void for both",
    "what_a_pass_would_not_show": "anything about real markets",
    "names_primary": True,
}


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _refused(code: str):
    return pytest.raises(ReplayRefused, match=f"^{code}:")


def _noise(count=COUNT, *, carry=0.0, seed=3) -> list[float]:
    rng, value, found = random.Random(seed), 0.0, []
    for _ in range(count):
        value = carry * value + rng.gauss(0.0, 1.0)
        found.append(value)
    return found


def _ledger(tmp_path, **label) -> ReplayLedger:
    """Two finished runs whose daily difference is :func:`_noise`."""
    ledger = ReplayLedger.create(
        tmp_path / "ledger.jsonl", **(label or {"data_label": "synthetic"})
    )
    rule = rules.DSimVersusDRec(
        candidate="C",
        comparator="A",
        alpha=0.05,
        dm_horizon=1,
        minimum_days=3,
        nominal_coverage=0.9,
        coverage_tolerance=0.0,
    )
    rules.pin(ledger, rule)
    days = [(date(2005, 1, 3) + timedelta(days=i)).isoformat() for i in range(COUNT + 1)]
    steps = [Step(day, closes) for day, closes in zip(days, days[1:], strict=False)]
    edge = dict(zip(days, _noise(), strict=False))
    for contestant in ("A", "C"):
        run_id = run_replay(
            ledger,
            contestant=contestant,
            settings={"arm": contestant},
            pairing={name: _hex(name) for name in ("architecture", "data", "seeds")},
            initial_weights_digest=_hex("w0"),
            steps=steps,
            predict=lambda day: {"day": day},
            outcome=lambda day: 0.0,
            score=lambda p, _, c=contestant: {"crps": 9.0 - (edge[p["day"]] if c == "C" else 0.0)},
            update=None,
        )
        ledger.finish_run(run_id)
    return ledger


def _calibrate(ledger, settings=SETTINGS) -> dict:
    return calibration.calibrate(
        ledger, settings, candidate_run="run-2", comparator_run="run-1", metric="crps"
    )


def test_the_textbook_edge_and_power_agree():
    figures = calibration.calibrate_series(_noise(), SETTINGS)["power"]
    assert figures["textbook_minimum_detectable_edge"] == pytest.approx(0.16, abs=0.005)
    assert figures["long_run_ratio"] == pytest.approx(1.0, abs=0.02)
    edge = figures["minimum_detectable_edge"]
    at_edge = calibration.calibrate_series(_noise(), replace(SETTINGS, power_at_edge=edge))
    assert at_edge["power"]["power_at_edge"]["overall"] == pytest.approx(0.8, abs=0.001)


def test_correlated_days_need_a_larger_edge():
    settings = replace(SETTINGS, hac_lags=10, target_false_alarm_rate=0.5)
    figures = calibration.calibrate_series(_noise(carry=0.5), settings)["power"]
    assert figures["long_run_ratio"] > 1.2
    assert figures["minimum_detectable_edge"] > 1.2 * figures["textbook_minimum_detectable_edge"]


def test_the_clip_scale_is_the_replay_standard_deviation():
    series = [*_noise(COUNT - 1), 50.0]
    clip = calibration.calibrate_series(series, SETTINGS)["clip"]
    assert clip["clip_scale"] == pytest.approx(statistics.stdev(series))
    assert clip["clip_level"] == 4.0 and clip["days_clipped"] == 1


def test_the_rollback_threshold_holds_the_false_alarm_rate():
    rollback = calibration.calibrate_series(_noise(), SETTINGS)["rollback"]
    assert rollback["seasons"] == rollback["separate_seasons"] == 20
    assert rollback["overlapping"] is False
    assert 0.0 < rollback["false_alarm_rate"] <= 0.05 and rollback["threshold"] > 0.0


def test_overlapping_seasons_are_reported_as_such():
    settings = replace(SETTINGS, season_length=8, resampled_seasons=200)
    rollback = calibration.calibrate_series(_noise(), settings)["rollback"]
    assert rollback["overlapping"] is True
    assert (rollback["seasons"], rollback["separate_seasons"]) == (200, 50)


def test_too_few_seasons_for_the_target_rate_is_a_coded_refusal():
    with _refused("cusum_calibration_refused"):
        calibration.calibrate_series(_noise(), replace(SETTINGS, season_length=40))  # ten seasons


def test_a_refusal_from_the_statistics_package_keeps_its_reason(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise ValueError("target_far is unattainable")

    monkeypatch.setattr(calibration, "calibrate_cusum_threshold", refuse)
    with pytest.raises(ReplayRefused, match="unattainable") as refused:
        calibration.calibrate_series(_noise(), SETTINGS)
    assert refused.value.code == "cusum_calibration_refused"


@pytest.mark.parametrize(
    ("series", "code"),
    [
        ([1.0] * 50, "no_variation"),
        ([1.0, 2.0], "too_few_days"),
        ([1.0, float("nan"), 2.0, 3.0], "invalid_number"),
    ],
)
def test_a_series_that_cannot_be_calibrated_is_refused(series, code):
    with _refused(code):
        calibration.calibrate_series(series, SETTINGS)


def test_every_setting_is_required():
    body = SETTINGS.to_dict()
    assert calibration.CalibrationSettings.from_mapping(body) == SETTINGS
    for name in body:
        with _refused("invalid_field"):
            calibration.CalibrationSettings.from_mapping(
                {key: value for key, value in body.items() if key != name}
            )


def test_differences_favour_the_contestant_when_positive(tmp_path):
    ledger = _ledger(tmp_path)
    found = calibration.replay_differences(
        ledger, candidate_run="run-2", comparator_run="run-1", metric="crps"
    )
    assert list(found.values()) == pytest.approx(_noise())
    with _refused("metric_missing"):
        calibration.replay_differences(
            ledger, candidate_run="run-2", comparator_run="run-1", metric="qlike"
        )


def test_synthetic_figures_leave_as_toy(tmp_path):
    record = _calibrate(_ledger(tmp_path))
    export = card_inputs(record, CARD)
    assert export["synthetic"] is True and export["promotes"] == "nothing"
    assert export["gate_card"]["provenance"] == "toy"
    assert export["rollback"]["false_alarm_rate"]["provenance"] == "toy"


def test_a_real_ledger_fills_the_gate_card_with_replay_provenance(tmp_path):
    ledger = _ledger(tmp_path, data_label="real", locked_plan_digest=_hex("made-up plan"))
    record = _calibrate(ledger)
    export = card_inputs(record, CARD)
    card = export["gate_card"]
    # The metric stays outside the card, which has no field for it.
    assert export["calibrated_metric"] == record["metric"]
    assert export["metric_check_required"] is True
    # The fields of tessera-trading-season-gate-card-v1, which refuses unknown and missing ones.
    assert set(card) == {
        "format",
        "question",
        "universe",
        "a_comparator",
        "daily_statistic",
        "test",
        "look_sizes",
        "clip_level",
        "minimum_detectable_edge",
        "alpha_slice",
        "mid_test_event_rules",
        "void_day_rule",
        "what_a_pass_would_not_show",
        "provenance",
        "primary_comparison",
        "clip_scale",
    }
    figures = record["figures"]
    assert card["format"] == "tessera-trading-season-gate-card-v1"
    assert card["provenance"] == "replay"
    assert (card["primary_comparison"], card["a_comparator"]) == ("C", "A")
    assert (card["look_sizes"], card["alpha_slice"]) == ([250], 0.05)
    assert card["clip_level"] == 4.0
    assert card["clip_scale"] == figures["clip"]["clip_scale"]
    assert card["minimum_detectable_edge"] == figures["power"]["minimum_detectable_edge"]
    assert export["locked_plan_digest"] == _hex("made-up plan")


def test_a_card_with_no_primary_spends_no_alpha(tmp_path):
    record = _calibrate(_ledger(tmp_path))
    card = card_inputs(record, {**CARD, "names_primary": False})["gate_card"]
    assert card["alpha_slice"] == 0.0 and "primary_comparison" not in card


def test_an_edited_calibration_or_a_sealed_date_is_not_exported(tmp_path):
    record = _calibrate(_ledger(tmp_path))
    with _refused("calibration_invalid"):
        card_inputs({**record, "provenance": "replay"}, CARD)
    with _refused("sealed_window_refused"):
        card_inputs(record, {**CARD, "question": "Does C win from 2023-01-03?"})


def _redigested(record, **changes) -> dict:
    """An edit by someone who also recomputes the digest, which has no key."""
    body = {**record, **changes}
    del body["calibration_digest"]
    return {**body, "calibration_digest": digest_of(body)}


def test_a_redigested_provenance_edit_is_refused(tmp_path):
    record = _calibrate(_ledger(tmp_path))
    assert card_inputs(_redigested(record), CARD) == card_inputs(record, CARD)
    plan, real = _hex("made-up plan"), labelled({}, "real")
    for changes in (
        {"provenance": "replay"},
        {"provenance": "replay", "locked_plan_digest": plan},
        {"provenance": "replay", "data_label": "real", "locked_plan_digest": plan},
        {"provenance": "replay", **real},  # no locked plan
        {"provenance": "toy", **real, "locked_plan_digest": plan},
        {"provenance": "other"},
        {"data_label": "other"},
        {"data_label": ["real"]},
        {"synthetic": False},
    ):
        with _refused("calibration_invalid"):
            card_inputs(_redigested(record, **changes), CARD)


def test_a_malformed_calibration_is_refused(tmp_path):
    record = _calibrate(_ledger(tmp_path))
    for name in record:
        with _refused("calibration_invalid"):
            card_inputs({key: value for key, value in record.items() if key != name}, CARD)
        if name not in ("format", "calibration_digest"):
            partial = {key: value for key, value in record.items() if key != name}
            with _refused("calibration_invalid"):
                card_inputs(_redigested(partial), CARD)
    figures = record["figures"]
    for changes in (
        {"extra": 1},
        {"settings": None},
        {"settings": {**record["settings"], "look_sizes": 250}},
        {"metric": 3},
        {"attempts": 2},
        {"last_day": "2023-01-03"},
        {"figures": []},
        {"figures": {**figures, "clip": None}},
        {"figures": {**figures, "clip": {**figures["clip"], "clip_scale": "1"}}},
        {"figures": {**figures, "clip": {**figures["clip"], "clip_scale": 10**400}}},
        {"figures": {**figures, "power": {}}},
        {"figures": {**figures, "rollback": {"threshold": 1.0}}},
    ):
        with _refused("calibration_invalid"):
            card_inputs(_redigested(record, **changes), CARD)
    for value in (None, [], "record"):
        with _refused("calibration_invalid"):
            card_inputs(value, CARD)


def test_card_inputs_command(tmp_path, capsys):
    ledger = _ledger(tmp_path)
    request = {
        "calibration": {
            "settings": SETTINGS.to_dict(),
            "metric": "crps",
            "candidate_run": "run-2",
            "comparator_run": "run-1",
        },
        "card": CARD,
    }
    path = tmp_path / "card.json"
    path.write_text(json.dumps(request))
    argv = ["replay", "card-inputs", "--ledger", str(ledger.path), "--input", str(path)]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == card_inputs(_calibrate(ledger), CARD)
