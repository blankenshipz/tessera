"""Season monitors (S22, item 7): they agree with ``tessera_stats``, and none can promote."""

from __future__ import annotations

import random
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_stats import (
    StopMonitor,
    band_at,
    calibrate_cusum_threshold,
    evaluate_planned_test,
)

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"),
)

from tessera_trading_tournament import monitors
from tessera_trading_tournament.monitors import (
    ROLLBACK_FALSE_ALARM_RATE,
    Figure,
    RollbackDetector,
    calibrate_rollback,
    display_band,
    fast_triggers,
    planned_test,
    stop_monitor,
)
from test_trading_tournament_commitments import assert_labelled, card, refused

SCALE = 0.1
RATE = Figure("false_stop_rate", 0.05, "replay")


def _noise(count: int, *, mean: float = 0.0, seed: int = 7) -> list[float]:
    draw = random.Random(seed)
    return [draw.gauss(mean, SCALE) for _ in range(count)]


def _card(**changes):
    return card(**{"look_sizes": (20, 40), "clip_scale": SCALE, **changes})


# -- the planned test ----------------------------------------------------------------------------


def test_the_planned_test_is_the_cards_one_sided_hac_test():
    series, gate_card = _noise(40, mean=0.03), _card()
    result = planned_test(series, gate_card)
    direct = evaluate_planned_test(
        series,
        look_sizes=(20, 40),
        alpha=0.05,
        spending="pocock",
        alternative="greater",
        clip_scale=SCALE,
        clip_multiple=4.0,
        use_hac=True,
    )
    assert_labelled(result)
    assert result["decision"] == direct.decision
    assert [look["z"] for look in result["looks"]] == [look.z for look in direct.looks]
    assert (result["alternative"], result["standard_error"]) == ("greater", "hac")
    assert result["gate_card_digest"] == gate_card.digest
    assert result["provenance"] == "replay"


def test_the_standard_error_accounts_for_serial_correlation():
    series = [0.05 + (0.1 if (i // 5) % 2 else -0.1) for i in range(20)]  # runs of five
    errors = [
        planned_test(series, _card(), hac_lags=lags)["looks"][0]["standard_error"]
        for lags in (0, 4)
    ]
    assert errors[1] > errors[0]


def test_only_a_gain_can_cross_the_one_sided_bound():
    gain = planned_test(_noise(20, mean=0.3), _card())
    loss = planned_test(_noise(20, mean=-0.3), _card())
    assert gain["looks"][0]["crossed"] is True and gain["decision"] != "continue"
    assert loss["looks"][0]["crossed"] is False and loss["decision"] == "continue"


def test_the_test_looks_only_at_the_cards_look_sizes():
    series = _noise(39)
    early = planned_test(series[:19], _card())
    assert_labelled(early)
    assert early["looks"] == [] and early["decision"] == "continue"
    assert planned_test(series[:20], _card())["looks"] == planned_test(series, _card())["looks"]


def test_outliers_are_clipped_at_four_replay_standard_deviations():
    series = _noise(20)
    spiked, capped = [50.0, *series[1:]], [4 * SCALE, *series[1:]]
    assert planned_test(spiked, _card())["looks"] == planned_test(capped, _card())["looks"]


def test_without_a_primary_no_test_runs_and_without_a_scale_none_can():
    with refused("no_primary_comparison"):
        planned_test(_noise(40), _card(primary_comparison=None, alpha_slice=0.0))
    with refused("clip_scale_missing"):
        planned_test(_noise(40), _card(clip_scale=None))


# -- the stop monitor ----------------------------------------------------------------------------


def test_the_stop_monitor_stops_a_contestant_that_is_worse():
    losing = _noise(200, mean=-0.2)
    result = stop_monitor(losing, _card(), false_stop_rate=RATE)
    direct = StopMonitor(clip_scale=SCALE, alpha=0.05).update_many([-x for x in losing])
    assert_labelled(result)
    assert result["decision"] == "stop"
    assert result["evidence"] == direct.evidence >= result["threshold"] == pytest.approx(20.0)
    assert result["observations"] == direct.n_obs < 200


@pytest.mark.parametrize("mean", [0.0, 0.2, 5.0])
def test_the_stop_monitor_never_promotes_however_good_the_record(mean):
    result = stop_monitor(_noise(300, mean=mean), _card(), false_stop_rate=RATE)
    assert result["decision"] == "continue" and result["may_promote"] is False


def test_a_stop_stays_on_when_the_record_recovers():
    series = [-0.4] * 50 + [0.4] * 500
    assert stop_monitor(series, _card(), false_stop_rate=RATE)["decision"] == "stop"


def test_the_stop_monitor_has_a_state_before_any_day():
    result = stop_monitor([], _card(), false_stop_rate=RATE)
    assert result["decision"] == "continue" and result["observations"] == 0
    assert result["evidence"] == pytest.approx(1.0)


# -- the rollback detector -----------------------------------------------------------------------


@pytest.fixture(scope="module")
def null_seasons():
    return [_noise(60, seed=seed) for seed in range(200)]


@pytest.fixture(scope="module")
def calibration(null_seasons):
    return calibrate_rollback(null_seasons, scale=SCALE, provenance="replay")


def test_rollback_is_calibrated_to_false_alarms_in_five_percent_of_seasons(
    null_seasons, calibration
):
    assert ROLLBACK_FALSE_ALARM_RATE == 0.05
    direct = calibrate_cusum_threshold(null_seasons, target_far=0.05, scale=SCALE, side="lower")
    assert calibration.threshold == direct.threshold
    alarmed = 0
    for season in null_seasons:
        detector = RollbackDetector(calibration)
        for value in season:
            detector.update(value)
        alarmed += detector.result()["action"] == "rollback"
    assert alarmed / len(null_seasons) == calibration.false_alarm_rate.value
    assert 0.0 < calibration.false_alarm_rate.value <= 0.05


def test_rollback_fires_on_a_drop_and_stays_on(calibration):
    detector = RollbackDetector(calibration)
    assert_labelled(detector.result())
    assert detector.result()["action"] == "continue"
    for _ in range(20):
        result = detector.update(-3 * SCALE)
    assert result["action"] == "rollback"
    for _ in range(100):
        result = detector.update(3 * SCALE)
    assert_labelled(result)
    assert result["statistic"] == 0.0 and result["action"] == "rollback"
    assert result["calibration"]["false_alarm_rate"]["provenance"] == "replay"


def test_rollback_ignores_a_gain_and_never_promotes(calibration):
    detector = RollbackDetector(calibration)
    for _ in range(100):
        result = detector.update(5 * SCALE)
    assert result["action"] == "continue" and result["may_promote"] is False


def test_too_few_null_seasons_cannot_calibrate(null_seasons):
    with refused("calibration_insufficient"):
        calibrate_rollback(null_seasons[:10], scale=SCALE, provenance="replay")


def test_a_calibration_that_core_refuses_is_the_same_coded_refusal(null_seasons, monkeypatch):
    def refuses(*_args, **_kwargs):
        raise ValueError("target_far=0.05 is unattainable with 10 null seasons")

    monkeypatch.setattr(monitors, "calibrate_cusum_threshold", refuses)
    with refused("calibration_insufficient") as caught:
        calibrate_rollback(null_seasons, scale=SCALE, provenance="replay")
    assert "unattainable with 10 null seasons" in caught.value.detail


@pytest.mark.parametrize(("threshold", "far"), [(1.0, 0.1), (0.0, 0.05)])
def test_a_returned_calibration_that_misses_the_target_is_refused(
    null_seasons, monkeypatch, threshold, far
):
    found = SimpleNamespace(threshold=threshold, empirical_far=far, n_seasons=10)
    monkeypatch.setattr(monitors, "calibrate_cusum_threshold", lambda *_a, **_k: found)
    with refused("calibration_insufficient"):
        calibrate_rollback(null_seasons, scale=SCALE, provenance="replay")


HEALTHY = {
    "equity": [100.0, 101.0, 100.5],
    "max_drawdown": 0.1,
    "forecasts": [0.1, -0.1],
    "covered_share": 1.0,
    "min_covered_share": 0.95,
}


@pytest.mark.parametrize(
    ("changes", "fired"),
    [
        ({}, []),
        ({"forecasts": [0.1, float("nan")]}, ["non_finite_forecast"]),
        ({"forecasts": [float("inf")]}, ["non_finite_forecast"]),
        ({"forecasts": []}, ["coverage_collapse"]),
        ({"covered_share": 0.94}, ["coverage_collapse"]),
        ({"covered_share": float("nan")}, ["coverage_collapse"]),
        ({"equity": [100.0, 120.0, 107.0]}, ["max_drawdown"]),
        ({"equity": [100.0, float("nan")]}, ["invalid_equity"]),
        ({"equity": [100.0, 0.0]}, ["invalid_equity"]),
    ],
)
def test_fast_triggers_roll_back_without_a_statistical_test(changes, fired):
    result = fast_triggers(**{**HEALTHY, **changes})
    assert_labelled(result)
    assert result["fired"] == fired
    assert result["action"] == ("rollback" if fired else "continue")
    assert result["may_promote"] is False
    assert result["observations"] == len({**HEALTHY, **changes}["equity"])


def test_fast_triggers_say_that_they_were_given_no_equity():
    result = fast_triggers(**{**HEALTHY, "equity": []})
    assert (result["observations"], result["drawdown"]) == (0, 0.0)


# -- the display band ----------------------------------------------------------------------------


def test_the_band_is_for_display_and_carries_no_decision():
    series = _noise(50, mean=0.3)
    result = display_band(series, _card(), error_rate=Figure("band_error", 0.05, "replay"))
    point = band_at(series, scale=SCALE, alpha=0.05)
    assert_labelled(result)
    assert (result["lower"], result["mean"], result["upper"]) == (
        point.lower,
        point.mean,
        point.upper,
    )
    assert result["display_only"] is True
    assert not {"decision", "action", "crossed", "stopped"} & set(result)


# -- provenance ----------------------------------------------------------------------------------


def test_every_figure_records_whether_it_is_toy_or_replay():
    for provenance in ("toy", "replay"):
        rate = Figure("false_stop_rate", 0.05, provenance)
        recorded = stop_monitor([0.0], _card(), false_stop_rate=rate)["false_stop_rate"]
        assert recorded == {"name": "false_stop_rate", "value": 0.05, "provenance": provenance}
    for provenance in ("", "guess", None):
        with refused("provenance_invalid"):
            Figure("power", 0.8, provenance)
    with refused("invalid_number"):
        Figure("power", float("nan"), "replay")


def test_a_toy_figure_is_refused_for_pre_registration(null_seasons):
    Figure("power", 0.8, "replay").require_pre_registerable()
    with refused("toy_provenance_refused"):
        Figure("power", 0.8, "toy").require_pre_registerable()
    toy = calibrate_rollback(null_seasons, scale=SCALE, provenance="toy")
    with refused("toy_provenance_refused"):
        toy.false_alarm_rate.require_pre_registerable()
    with refused("toy_provenance_refused"):
        _card(provenance="toy").require_pre_registerable()
