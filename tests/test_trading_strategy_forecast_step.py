"""The walk-forward forecast step and its hand-over to the S21 book. Synthetic rows only."""

from __future__ import annotations

import random
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "strategy"):
    _src = str(_PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
from tessera_trading_book.planner import rank_scores  # noqa: E402
from tessera_trading_forecast.baselines import PRICE_FEATURES, FeatureRow  # noqa: E402
from tessera_trading_forecast.records import (  # noqa: E402
    QUANTILE_LEVELS,
    ForecastFile,
    quantile_rows,
    rank_score_rows,
    read_forecast_file,
)
from tessera_trading_strategy import forecast_step  # noqa: E402
from tessera_trading_strategy.book_step import build_replay_periods, run_book  # noqa: E402
from tessera_trading_strategy.errors import StrategyError  # noqa: E402
from tessera_trading_strategy.forecast_step import session_forecast, walk_forward  # noqa: E402

TARGET, HORIZON = "open_to_open_1d", 1
NAMES = tuple(f"n{index}" for index in range(8))
SESSIONS = tuple(
    day.isoformat()
    for day in (date(2010, 1, 4) + timedelta(days=offset) for offset in range(28))
    if day.weekday() < 5
)
AS_OF = {session: f"{session}T21:15:00Z" for session in SESSIONS}
FOLD = SESSIONS[8:14]
DECISIONS = {session: AS_OF[session] for session in FOLD}


def _rows() -> list[FeatureRow]:
    """The label is ret_1 plus noise, known at the decision time two sessions later."""
    source = random.Random(5)
    rows = []
    for index, session in enumerate(SESSIONS[:-2]):
        for name in NAMES:
            features = {feature: source.gauss(0, 1) for feature in PRICE_FEATURES}
            rows.append(
                FeatureRow(
                    as_of=AS_OF[session],
                    instrument=name,
                    features=features,
                    label=features["ret_1"] + source.gauss(0, 0.05),
                    label_known_at=AS_OF[SESSIONS[index + 2]],
                )
            )
    return rows


ROWS = _rows()


def _run(out, rows=ROWS, decisions=DECISIONS, **options):
    return walk_forward(rows, decisions, out, target=TARGET, horizon=HORIZON, **options)


def _bytes(out) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in out.iterdir()}


def _refused(code: str, call) -> None:
    with pytest.raises(StrategyError) as caught:
        call()
    assert caught.value.code == code


def test_every_decision_session_gets_a_file_and_its_own_scores(tmp_path):
    found = _run(tmp_path / "out", synthetic=True)
    assert [item.session for item in found] == list(FOLD)
    files = [read_forecast_file(path) for path in sorted((tmp_path / "out").iterdir())]
    assert [item.as_of for item in files] == [AS_OF[session] for session in FOLD]
    for item, file in zip(found, files, strict=True):
        assert file.synthetic and file.producer == "ridge"
        assert item.scores == file.rank_scores(TARGET, HORIZON)
        assert set(item.scores) == set(NAMES)
        # The planted signal is learned.
        signal = {r.instrument: r.features["ret_1"] for r in ROWS if r.as_of == item.as_of}
        assert max(item.scores, key=item.scores.get) in sorted(signal, key=signal.get)[-2:]


def test_a_rerun_is_byte_identical_and_never_overwrites(tmp_path):
    _run(tmp_path / "a")
    _run(tmp_path / "b", rows=list(reversed(ROWS)))
    before = _bytes(tmp_path / "a")
    assert before == _bytes(tmp_path / "b")
    _refused(forecast_step.FORECAST_FILE_EXISTS, lambda: _run(tmp_path / "a"))
    assert _bytes(tmp_path / "a") == before


def test_each_fit_sees_exactly_the_labels_known_at_its_decision_time(tmp_path, monkeypatch):
    seen = []
    real = forecast_step.design_matrix

    def spy(rows):
        seen.append(list(rows))
        return real(rows)

    monkeypatch.setattr(forecast_step, "design_matrix", spy)
    _run(tmp_path / "out")
    assert len(seen) == len(FOLD)
    for session, used in zip(FOLD, seen, strict=True):
        assert max(row.label_known_at for row in used) == AS_OF[session]  # known then is enough
        # Two sessions back is the last matured one; yesterday's label is still open.
        last = SESSIONS.index(session) - 2
        assert {row.as_of for row in used} == {AS_OF[s] for s in SESSIONS[: last + 1]}


@pytest.mark.parametrize("session", FOLD)
def test_an_unknown_label_cannot_change_a_forecast_but_a_known_one_does(tmp_path, session):
    only = {session: AS_OF[session]}
    base = _run(tmp_path / "base", decisions=only)

    def shocked(chosen):
        return [replace(r, label=-50.0 * r.label) if chosen(r) else r for r in ROWS]

    unknown = shocked(lambda r: r.label_known_at > AS_OF[session])
    assert _run(tmp_path / "unknown", rows=unknown, decisions=only) == base
    assert _bytes(tmp_path / "unknown") == _bytes(tmp_path / "base")
    just_known = shocked(lambda r: r.label_known_at == AS_OF[session])
    assert _run(tmp_path / "known", rows=just_known, decisions=only) != base
    # Later rows do not matter either, and other sessions of the fold do not.
    past = [row for row in ROWS if row.as_of <= AS_OF[session]]
    assert _run(tmp_path / "past", rows=past, decisions=only) == base
    assert base[0] in _run(tmp_path / "fold")


def test_a_label_a_second_late_is_not_trained_on(tmp_path):
    session = FOLD[0]
    late = [
        replace(row, label_known_at=f"{session}T21:15:01Z")
        if row.label_known_at == AS_OF[session]
        else row
        for row in ROWS
    ]
    without = [row for row in ROWS if row.label_known_at != AS_OF[session]]
    only = {session: AS_OF[session]}
    assert _run(tmp_path / "a", late, only) == _run(tmp_path / "b", without, only)


def _with_quantiles() -> ForecastFile:
    as_of = AS_OF[FOLD[0]]
    scores = {name: float(index) for index, name in enumerate(NAMES)}
    spread = {name: [score + level for level in QUANTILE_LEVELS] for name, score in scores.items()}
    rows = [
        *rank_score_rows(as_of, TARGET, HORIZON, scores),
        *quantile_rows(as_of, TARGET, HORIZON, spread),
        *rank_score_rows(as_of, TARGET, 5, dict.fromkeys(NAMES, 9.0)),
    ]
    return ForecastFile("ridge", as_of, tuple(rows))


def test_a_file_with_quantile_rows_yields_rank_scores_the_book_accepts():
    file, fill = _with_quantiles(), SESSIONS[9]
    with pytest.raises(ValueError, match="rank_score records only"):
        rank_scores(file.rows, fill)

    found = session_forecast(file, FOLD[0], TARGET, HORIZON)
    assert found.scores == {name: float(index) for index, name in enumerate(NAMES)}
    period = build_replay_periods(
        SESSIONS,
        [found],
        {name: dict.fromkeys(SESSIONS, 10.0) for name in NAMES},
        {FOLD[0]: book.MarketInputs(dollar_volume=dict.fromkeys(NAMES, 1e6))},
    )[0]
    assert period.period == fill
    as_of, scores = rank_scores(period.forecasts, period.period)
    assert as_of == file.as_of != fill
    assert dict(scores) == found.scores


def test_the_real_as_of_reaches_the_book_run(tmp_path):
    decisions = {s: datetime.fromisoformat(AS_OF[s]).astimezone(UTC) for s in FOLD}
    forecasts = _run(tmp_path / "out", decisions=decisions)
    assert [item.as_of for item in forecasts] == [AS_OF[session] for session in FOLD]
    market = book.MarketInputs(dollar_volume=dict.fromkeys(NAMES, 1e6))
    run = run_book(
        SESSIONS[:16],
        forecasts,
        {name: dict.fromkeys(SESSIONS[:16], 10.0) for name in NAMES},
        dict.fromkeys(FOLD, market),
        book.PlannerConfig(cost_bps_per_side=10),
        book.BookLimits(),
    )
    made = [(p.period, p.forecast_session, p.forecast_as_of) for p in run.periods]
    traded = [(SESSIONS[i + 9], session, AS_OF[session]) for i, session in enumerate(FOLD)]
    assert made[: len(FOLD)] == traded


def test_what_cannot_be_forecast_is_refused_and_nothing_is_written(tmp_path):
    out = tmp_path / "out"
    cases = [
        (forecast_step.FORECAST_SESSIONS_INVALID, {}, {}),
        (
            forecast_step.FORECAST_SESSIONS_INVALID,
            {FOLD[0]: AS_OF[FOLD[1]], FOLD[1]: AS_OF[FOLD[0]]},
            {},
        ),
        # The first can be forecast, the second has no rows.
        (
            forecast_step.FORECAST_WITHOUT_ROWS,
            {FOLD[0]: AS_OF[FOLD[0]], SESSIONS[-1]: AS_OF[SESSIONS[-1]]},
            {},
        ),
        (forecast_step.TRAINING_ROWS_INSUFFICIENT, {SESSIONS[1]: AS_OF[SESSIONS[1]]}, {}),
        (forecast_step.MODEL_UNSUPPORTED, DECISIONS, {"model": "lightgbm"}),
    ]
    for code, decisions, options in cases:
        _refused(code, lambda d=decisions, o=options: _run(out, decisions=d, **o))
    assert not out.exists()
    _refused(
        forecast_step.FORECAST_WITHOUT_SCORES,
        lambda: session_forecast(_with_quantiles(), FOLD[0], "other_target", HORIZON),
    )
