"""S47's evaluation views fed with trailing dollar volume. Synthetic rows."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading",
    "tessera-trading-book",
    "tessera-trading-evaluation",
    "tessera-trading-forecast",
    "tessera-trading-historicaldata",
    "tessera-trading-panel",
    "tessera-trading-securitymaster",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_evaluation import (  # noqa: E402
    REPORT_ORDER,
    build_record,
    strategy_from_view,
)
from tessera_trading_strategy import evaluation_adapter as adapter  # noqa: E402
from tessera_trading_strategy.book_step import SessionForecast  # noqa: E402
from tessera_trading_strategy.errors import (  # noqa: E402
    OPTIONAL_PACKAGE_ABSENT,
    StrategyError,
)

DAY, NEXT, AFTER = "2024-01-02", "2024-01-03", "2024-01-04"
SCORES = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0}
RETURNS = {"A": 0.10, "B": 0.00, "C": 0.05, "D": -0.05}
VOLUME = {"A": 300.0, "B": 100.0, "C": 100.0, "D": 300.0}


def _forecast(session=DAY, scores=SCORES) -> SessionForecast:
    return SessionForecast(session, f"{session}T23:00:00Z", scores)


def _table(volume=VOLUME, returns=RETURNS, scores=SCORES, **extra) -> adapter.EvaluationRows:
    return adapter.evaluation_rows(
        [_forecast(scores=scores)], {DAY: returns}, {DAY: volume}, **extra
    )


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(StrategyError) as error:
        call(*args, **kwargs)
    return error.value.code


def _titles(value) -> list[str]:
    if isinstance(value, dict):
        own = [item for key, item in value.items() if key == "title"]
        return own + [title for item in value.values() for title in _titles(item)]
    if isinstance(value, list):
        return [title for item in value for title in _titles(item)]
    return []


def test_the_market_cap_column_is_the_trailing_dollar_volume():
    rows = _table().rows
    assert [row["instrument"] for row in rows] == ["A", "B", "C", "D"]
    for row in rows:
        assert row["market_cap"] == row["dollar_volume"] == VOLUME[row["instrument"]]
        assert row["weight_basis"] == "trailing_dollar_volume"


def test_the_result_is_weighted_by_dollar_volume_and_says_so():
    result = adapter.dollar_volume_views(_table(), quantile=0.5)
    assert result["weight_basis"] == "trailing_dollar_volume"
    assert "No market capitalization was used" in result["weight_basis_note"]
    assert [view["weighting"] for view in result["views"]] == [
        "trailing_dollar_volume",
        "equal",
        "trailing_dollar_volume",
    ]
    # Long A .75 and B .25, short D .75 and C .25: .075 - (-.0375 + .0125).
    assert result["views"][0]["mean_gross_return"] == pytest.approx(0.10)


def test_no_title_says_value_weighted():
    result = adapter.dollar_volume_views(_table(), quantile=0.5)
    assert result["title"].lower() == "dollar-volume-weighted top 500"
    titles = _titles(result)
    assert len(titles) == 1 + len(REPORT_ORDER)
    for title in titles:
        plain = title.lower().replace("-", " ").replace("_", " ")
        assert "value weighted" not in plain
        assert "market cap" not in plain
        assert "dollar volume" in plain
    assert set(adapter.VIEW_TITLES) == set(REPORT_ORDER)


def test_names_without_a_positive_proxy_are_left_out_and_listed():
    scores = {**SCORES, "HALTED": 9.0, "NEGATIVE": 8.0, "NEW": 7.0}
    # Their returns are absent too: they were never candidates.
    table = _table({**VOLUME, "HALTED": 0.0, "NEGATIVE": -1.0}, scores=scores)
    assert [row["instrument"] for row in table.rows] == ["A", "B", "C", "D"]
    result = adapter.dollar_volume_views(table, quantile=0.5)
    assert result["proxy_exclusions"] == [
        {"session": DAY, "entity": "HALTED", "reason": "non_positive_dollar_volume"},
        {"session": DAY, "entity": "NEGATIVE", "reason": "non_positive_dollar_volume"},
        {"session": DAY, "entity": "NEW", "reason": "no_trailing_dollar_volume"},
    ]
    plain = adapter.dollar_volume_views(_table(), quantile=0.5)
    assert plain["proxy_exclusions"] == []
    assert plain["views"] == result["views"]


def test_a_session_with_no_usable_name_is_refused_not_skipped():
    assert _code(_table, dict.fromkeys(VOLUME, 0.0)) == adapter.EVALUATION_SESSION_EMPTY


def test_a_missing_return_is_refused_not_dropped():
    returns = {name: value for name, value in RETURNS.items() if name != "D"}
    assert _code(_table, returns=returns) == adapter.EVALUATION_RETURN_MISSING


def test_bad_inputs_are_refused():
    bad = adapter.INVALID_EVALUATION_INPUTS
    assert _code(_table, {**VOLUME, "A": float("nan")}) == bad
    assert _code(_table, returns={**RETURNS, "A": float("inf")}) == bad
    assert _code(_table, return_dates={}) == bad
    assert _code(adapter.evaluation_rows, [], {}, {}) == bad
    assert _code(adapter.evaluation_rows, [_forecast()], {DAY: RETURNS}, {}) == bad
    twice = [_forecast(), _forecast()]
    assert _code(adapter.evaluation_rows, twice, {DAY: RETURNS}, {DAY: VOLUME}) == bad


def test_an_evaluation_refusal_keeps_its_code():
    assert _code(adapter.dollar_volume_views, _table(), quantile=0.9) == "parameter_invalid"


def test_the_result_still_fits_the_evaluation_record_and_controls():
    table = adapter.evaluation_rows(
        [_forecast(NEXT), _forecast(DAY)],
        {DAY: RETURNS, NEXT: RETURNS},
        {DAY: VOLUME, NEXT: VOLUME},
        return_dates={DAY: NEXT, NEXT: AFTER},
        evidence_class="replay",
        synthetic=True,
    )
    section = adapter.dollar_volume_views(table, quantile=0.5)
    record = build_record({"views": section}, evidence_class="replay")
    assert record["synthetic"] is True
    assert record["views"]["weight_basis"] == "trailing_dollar_volume"
    assert len(strategy_from_view(section)) == 2


def test_an_absent_evaluation_package_is_a_coded_refusal(monkeypatch):
    table = _table()  # building the rows does not need it
    monkeypatch.setitem(sys.modules, "tessera_trading_evaluation", None)
    assert _code(adapter.dollar_volume_views, table, quantile=0.5) == OPTIONAL_PACKAGE_ABSENT


def test_a_broken_evaluation_package_is_not_called_absent(monkeypatch):
    def broken(_name):
        raise ModuleNotFoundError("No module named 'other'", name="other")

    monkeypatch.setattr(adapter.importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        adapter.dollar_volume_views(_table())


def test_importing_the_adapter_does_not_import_the_evaluation_package():
    probe = (
        f"import sys; sys.path[:0] = {sys.path!r}\n"
        "import tessera_trading_strategy.evaluation_adapter\n"
        "assert 'tessera_trading_evaluation' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)
