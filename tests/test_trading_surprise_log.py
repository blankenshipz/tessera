"""The surprise log: pre-commitment, PIT, and its three consumers. All data is synthetic."""

from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-forecast" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_forecast import cli  # noqa: E402
from tessera_trading_forecast.records import (  # noqa: E402
    QUANTILE_LEVELS,
    ForecastFile,
    ForecastRow,
    quantile_rows,
    rank_score_rows,
    write_forecast_file,
)
from tessera_trading_forecast.surprise import (  # noqa: E402
    FingerprintRecord,
    Outcome,
    SurpriseError,
    SurpriseRow,
    daily_mean_surprise,
    pit_from_quantiles,
    pit_from_samples,
    pit_shape,
    recalibrate,
    stress_library,
    surprise_log,
)

from tessera_control import research_modules  # noqa: E402
from tessera_stats._normal import norm_ppf  # noqa: E402
from tessera_stats.conformal import AciState, ConformalPidState  # noqa: E402

AS_OF = "2026-01-05T21:00:00Z"
RECORDED = "2026-01-05T21:30:00Z"
KNOWN = "2026-01-06T21:00:00Z"
LATER = "2026-01-07T00:00:00Z"
TARGET = "residual_return"
NORMAL = tuple(norm_ppf(level) for level in QUANTILE_LEVELS)


def _forecast(names=("a", "b", "c")) -> ForecastFile:
    rows = quantile_rows(AS_OF, TARGET, 1, {name: NORMAL for name in names})
    rows += [ForecastRow(AS_OF, "s", TARGET, 1, "sample", str(i), i) for i in range(9)]
    rows += rank_score_rows(AS_OF, TARGET, 1, {"only_ranked": 1.0})
    return ForecastFile("ridge", AS_OF, tuple(rows), synthetic=True)


def _outcome(name="a", value=0.0, known_at=KNOWN, as_of=AS_OF, opens=None) -> Outcome:
    return Outcome(as_of, name, TARGET, 1, value, known_at, opens)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(SurpriseError) as refused:
        call(*args, **kwargs)
    return refused.value.code


def _log(outcomes, *, recorded=RECORDED, digest=None, evaluated_at=LATER, max_delay=None):
    forecast = _forecast()
    record = FingerprintRecord(digest or forecast.fingerprint, recorded)
    return surprise_log(
        forecast,
        record,
        outcomes,
        evaluated_at=evaluated_at,
        max_recording_delay_seconds=max_delay,
    )


def test_a_committed_forecast_is_scored() -> None:
    log = _log([_outcome("b", 2.0), _outcome("a", 0.0), _outcome("s", 100.0)])
    rows = {row.instrument: row for row in log.rows}
    assert rows["a"].pit == pytest.approx(0.5) and rows["a"].surprise == pytest.approx(0.0)
    # 2.0 lies between the 0.975 and 0.99 normal quantiles.
    assert 0.975 < rows["b"].pit < 0.99 and rows["b"].surprise > 3.0
    # Nine samples can show a PIT of at most 9.5/10, however far out the outcome is.
    assert rows["s"].pit == pytest.approx(0.95)
    assert log.pending == (("c", TARGET, 1),)
    payload = log.as_dict()
    assert payload["synthetic"] is True and payload["pending"][0]["instrument"] == "c"
    (daily,) = payload["daily_mean_surprise"]
    assert daily["names"] == 3
    assert daily["mean"] == pytest.approx(sum(r.surprise for r in log.rows) / 3)
    assert all("extrapolated" not in row for row in payload["rows"])
    assert "pending" not in _log([_outcome(n) for n in "abcs"]).as_dict()


@pytest.mark.parametrize("recorded", [KNOWN, LATER])
def test_a_fingerprint_recorded_at_or_after_the_outcome_is_refused(recorded) -> None:
    assert _code(_log, [_outcome()], recorded=recorded) == "fingerprint_not_before_outcome"


def test_one_early_outcome_is_enough_to_refuse() -> None:
    outcomes = [_outcome("a"), _outcome("b", known_at="2026-01-05T21:15:00Z")]
    assert _code(_log, outcomes) == "fingerprint_not_before_outcome"


def test_an_outcome_for_another_as_of_is_refused() -> None:
    other = _outcome("b", as_of="2026-01-04T21:00:00Z")
    assert _code(_log, [_outcome("a"), other]) == "outcome_as_of_mismatch"


# A five-session label: as of Monday's close, measured from Tuesday's open, known on Monday.
OPENS = "2026-01-06T14:30:00Z"
FIVE_LATER = "2026-01-12T21:00:00Z"


@pytest.mark.parametrize("recorded", [OPENS, "2026-01-08T21:30:00Z"])
def test_a_fingerprint_recorded_inside_the_label_window_is_refused(recorded) -> None:
    given = {"recorded": recorded, "evaluated_at": FIVE_LATER}
    inside = _outcome("b", known_at=FIVE_LATER, opens=OPENS)
    code = "fingerprint_not_before_window"
    assert _code(_log, [_outcome("a", known_at=FIVE_LATER), inside], **given) == code
    # Without the window, known_at alone does not show the problem.
    assert _log([_outcome("a", known_at=FIVE_LATER)], **given).rows


def test_a_fingerprint_recorded_before_the_label_window_is_accepted() -> None:
    outcome = _outcome(known_at=FIVE_LATER, opens=OPENS)
    for recorded in (AS_OF, RECORDED, "2026-01-06T14:29:59Z"):
        log = _log([outcome], recorded=recorded, evaluated_at=FIVE_LATER, max_delay=86400)
        assert [row.instrument for row in log.rows] == ["a"]


def test_a_fingerprint_recorded_too_long_after_the_as_of_time_is_refused() -> None:
    # RECORDED is 1800 seconds after AS_OF; the limit itself is allowed.
    assert _log([_outcome()], max_delay=1800).rows
    assert _code(_log, [_outcome()], max_delay=1799) == "recording_delay_exceeded"
    assert _log([_outcome()], recorded=AS_OF, max_delay=0).rows
    for bad in (-1, math.nan, math.inf, True):
        with pytest.raises(ValueError, match="max_recording_delay_seconds"):
            _log([_outcome()], max_delay=bad)


def test_a_changed_forecast_is_refused() -> None:
    assert _code(_log, [_outcome()], digest="0" * 64) == "fingerprint_mismatch"
    committed = _forecast()
    edited = ForecastFile("ridge", AS_OF, committed.rows[23:], synthetic=True)
    record = FingerprintRecord(committed.fingerprint, RECORDED)
    refused = _code(surprise_log, edited, record, [_outcome("b")], evaluated_at=LATER)
    assert refused == "fingerprint_mismatch"


def test_other_refusals() -> None:
    before = "2026-01-05T20:00:00Z"
    assert _code(_log, [_outcome()], recorded=before) == "fingerprint_before_as_of"
    assert _code(_log, [_outcome()], evaluated_at="2026-01-06T20:59:59Z") == "outcome_not_mature"
    assert _code(_log, [_outcome(), _outcome()]) == "duplicate_outcome"
    assert _code(_log, [_outcome("only_ranked")]) == "no_distribution"
    assert _code(_log, [_outcome("stranger")]) == "no_distribution"
    assert _code(_log, []) == "no_outcomes"
    assert _code(_outcome, value=math.nan) == "outcome_invalid"
    for huge in (10**400, -(10**400)):
        with pytest.raises(SurpriseError, match="must be finite"):
            _outcome(value=huge)
    assert _code(_outcome, opens=KNOWN) == "outcome_invalid"
    with pytest.raises(ValueError, match="window_opens_at"):
        _outcome(opens="2026-01-06")
    assert _code(FingerprintRecord, "ABC", RECORDED) == "fingerprint_invalid"


def test_pit_from_quantiles() -> None:
    for level, value in zip(QUANTILE_LEVELS, NORMAL, strict=True):
        assert pit_from_quantiles(value, NORMAL) == (pytest.approx(level), False)
    low, flag = pit_from_quantiles(-4.0, NORMAL)
    lower, _ = pit_from_quantiles(-5.0, NORMAL)
    assert flag and 0.0 < lower < low < 0.01
    high, flag = pit_from_quantiles(4.0, NORMAL)
    assert flag and high == pytest.approx(1.0 - low)
    # Continuous at the edge of the grid.
    assert pit_from_quantiles(NORMAL[0] - 1e-9, NORMAL)[0] == pytest.approx(0.01)
    # A point mass over every level sits in the middle; beyond it there is no tail.
    assert pit_from_quantiles(0.0, [0.0] * 23) == (0.5, False)
    assert pit_from_quantiles(-1.0, [0.0] * 23) == (0.0, True)
    with pytest.raises(ValueError, match="decrease"):
        pit_from_quantiles(0.0, [1.0, *[0.0] * 22])


def test_pit_from_samples_is_strictly_inside_the_unit_interval() -> None:
    assert pit_from_samples(-1.0, [0.0, 1.0, 2.0]) == pytest.approx(0.125)
    assert pit_from_samples(1.0, [0.0, 1.0, 2.0]) == pytest.approx(0.5)
    assert pit_from_samples(9.0, [0.0, 1.0, 2.0]) == pytest.approx(0.875)


def _rows(scale: float, days: int = 60, names: int = 50, seed: int = 9) -> list[SurpriseRow]:
    """Outcomes N(0, scale²) against a N(0, 1) forecast."""
    rng = random.Random(seed)
    rows = []
    for day in range(days):
        as_of = f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}T21:00:00Z"
        for name in range(names):
            pit, extrapolated = pit_from_quantiles(rng.gauss(0, scale), NORMAL)
            surprise = -math.log(max(2.0 * min(pit, 1.0 - pit), 1e-15))
            rows.append(SurpriseRow(as_of, f"n{name}", TARGET, 1, pit, surprise, extrapolated))
    return rows


def test_a_calibrated_forecast_has_a_flat_pit_and_mean_surprise_one() -> None:
    rows = _rows(1.0)
    assert pit_shape(rows).shape == "flat"
    daily = daily_mean_surprise(rows)
    assert len(daily) == 60 and list(daily) == sorted(daily)
    assert sum(daily.values()) / 60 == pytest.approx(1.0, abs=0.06)
    assert pit_shape(_rows(3.0)).shape == "u_shape"
    assert pit_shape(_rows(0.3)).shape == "hump"


@pytest.mark.parametrize("state", [AciState(gamma=0.05), ConformalPidState(kp=0.05, ki=0.02)])
def test_recalibration_widens_ranges_that_are_too_narrow(state) -> None:
    result = recalibrate(state, _rows(2.0), tolerance=0.03)
    assert result.triggered and result.miss_rate > 0.13
    # A smaller alpha_t is a wider range.
    assert result.alpha_after < result.alpha_before == 0.1
    assert result.days == state.steps == 60
    calm = recalibrate(AciState(gamma=0.005), _rows(1.0), tolerance=0.03)
    assert not calm.triggered and calm.miss_rate == pytest.approx(0.1, abs=0.03)


def test_recalibration_judges_a_whole_day_at_one_level() -> None:
    day = [SurpriseRow(AS_OF, name, TARGET, 1, 0.01, 3.9) for name in "abcd"]
    state = AciState(target_alpha=0.1, gamma=0.5)
    result = recalibrate(state, day, tolerance=0.0)
    # Row by row, the first miss would have pushed alpha_t below 0 and hidden the others.
    assert result.miss_rate == 1.0 and state.steps == 1
    with pytest.raises(ValueError, match="twice"):
        recalibrate(state, day * 2, tolerance=0.0)
    with pytest.raises(ValueError, match="tolerance"):
        recalibrate(state, day, tolerance=-1.0)


def test_stress_library_is_the_top_one_percent_in_a_fixed_order() -> None:
    rows = _rows(1.0)
    chosen = stress_library(rows)
    assert len(chosen) == 30
    cut = min(row.surprise for row in chosen)
    assert sum(1 for row in rows if row.surprise > cut) < 30
    shuffled = rows[:]
    random.Random(1).shuffle(shuffled)
    assert stress_library(shuffled) == chosen
    tied = [SurpriseRow(AS_OF, f"n{i:03d}", TARGET, 1, 0.5, 0.0) for i in range(101)]
    assert [row.instrument for row in stress_library(reversed_rows(tied))] == ["n000", "n001"]
    assert len(stress_library(tied[:1])) == 1


def reversed_rows(rows):
    return list(reversed(rows))


def test_consumers_take_one_target_and_horizon() -> None:
    mixed = [SurpriseRow(AS_OF, "a", TARGET, h, 0.5, 0.0) for h in (1, 5)]
    for consumer in (daily_mean_surprise, pit_shape, stress_library):
        with pytest.raises(ValueError, match="one target and horizon"):
            consumer(mixed)
        with pytest.raises(ValueError, match="at least one"):
            consumer([])


def test_cli_surprise(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    path, outcomes = tmp_path / "f.jsonl", tmp_path / "o.jsonl"
    digest = write_forecast_file(path, _forecast())
    row = {"as_of": AS_OF, "instrument": "a", "target": TARGET, "horizon": 1, "value": -9.0}
    row["known_at"] = KNOWN
    outcomes.write_text(json.dumps(row) + "\n")

    def call(recorded: str, *more: str) -> int:
        command = ["forecast", "--state-dir", str(tmp_path / "state"), "surprise", str(path)]
        command += ["--fingerprint", digest, "--recorded-at", recorded]
        return cli.main([*command, "--outcomes", str(outcomes), *more])

    assert call(RECORDED, "--evaluated-at", LATER) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "tessera-trading-surprise-v1"
    assert payload["forecast_fingerprint"] == digest and payload["synthetic"] is True
    assert payload["rows"][0]["extrapolated"] is True
    assert call(KNOWN, "--evaluated-at", LATER) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("fingerprint_not_before_outcome:")
    outcomes.write_text(json.dumps({**row, "window_opens_at": OPENS}))
    assert call(RECORDED, "--evaluated-at", LATER) == 0
    capsys.readouterr()
    # A record made 30 minutes after the as-of time, against a bound at and just under that.
    for limit, status in (("1800", 0), ("1799", 2)):
        bound = ("--evaluated-at", LATER, "--max-recording-delay-seconds", limit)
        assert call(RECORDED, *bound) == status
    assert capsys.readouterr().err.startswith("recording_delay_exceeded:")
    for bad in ("-1", "nan", "inf", "soon"):
        with pytest.raises(SystemExit) as refused:
            call(RECORDED, f"--max-recording-delay-seconds={bad}")
        assert refused.value.code == 2
        assert "non-negative finite number" in capsys.readouterr().err
    unbound = {name: value for name, value in row.items() if name != "as_of"}
    for changed, recorded, code in (
        ({**row, "window_opens_at": OPENS}, OPENS, "fingerprint_not_before_window"),
        ({**row, "as_of": "2026-01-04T21:00:00Z"}, RECORDED, "outcome_as_of_mismatch"),
        ({**row, "window_opens_at": None}, RECORDED, "outcome_invalid"),
        ({**row, "pnl": 1}, RECORDED, "outcome_invalid"),
        (unbound, RECORDED, "outcome_invalid"),
    ):
        outcomes.write_text(json.dumps(changed))
        assert call(recorded, "--evaluated-at", LATER) == 2
        assert capsys.readouterr().err.startswith(f"{code}:")
