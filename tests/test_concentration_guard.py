"""``scoring.concentration``: a net return that comes from one calendar year is killed.
Synthetic values only."""

from __future__ import annotations

import pytest
from test_cost_convention import GateBound, enforce_gate_terms
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    WINNING,
    _clean_modules,
    _example_scoring,
    _terms_of,
)

from tessera_control.score_terms import ScoreTermsRefused
from tessera_control.scoring_harness import (
    ConcentrationTerm,
    CostModel,
    GateTerms,
    ScoringRefused,
    period_year,
    score_period_returns,
)

TERM = {"group": "calendar_year", "max_share": 0.5, "min_positive_groups": 3}
SHARE = "concentration_share_above_max"
NET = "concentration_net_not_positive"
GROUPS = "concentration_too_few_positive_groups"


def _years(**nets: float) -> list[dict]:
    """Ten untraded periods a year whose returns add up to that year's net (``y2019=0.6``)."""
    return [
        {
            "period": f"{year[1:]}-01-{day + 1:02d}",
            "gross_return": net / 10 + (0.001 if day % 2 else -0.001),
            "turnover": 0.0,
        }
        for year, net in nets.items()
        for day in range(10)
    ]


def _score(periods, *, max_share=0.5, min_positive_groups=3):
    return score_period_returns(
        periods,
        cost_model=CostModel(5.0),
        n_resamples=60,
        terms=GateTerms(concentration=ConcentrationTerm(max_share, min_positive_groups)),
    )


def test_one_year_with_sixty_percent_of_the_net_is_killed():
    scored = _score(_years(y2019=0.6, y2020=0.2, y2021=0.2))
    found = scored.concentration
    assert (found.largest_group, found.positive_groups) == ("2019", 3)
    assert found.largest_share == pytest.approx(0.6)
    assert scored.kill.fired is False and scored.killed is True
    [kill] = scored.kills
    assert (kill.rule, kill.threshold) == (SHARE, 0.5)
    assert kill.observed == pytest.approx(0.6)


def test_a_net_that_is_not_positive_is_killed():
    scored = _score(_years(y2019=0.3, y2020=0.1, y2021=0.1, y2022=-0.7))
    assert scored.concentration.total_net < 0 and scored.concentration.largest_share is None
    assert [kill.rule for kill in scored.kills] == [NET]
    flat = _score(
        [
            {"period": f"{2019 + i // 2}-01-0{i % 2 + 1}", "gross_return": r, "turnover": 0.0}
            for i, r in enumerate((0.25, -0.25) * 3)
        ]
    )
    assert flat.concentration.total_net == 0.0
    assert [kill.rule for kill in flat.kills] == [NET, GROUPS]


def test_too_few_positive_years_are_killed():
    scored = _score(_years(y2019=0.4, y2020=0.4, y2021=-0.01), max_share=0.6)
    [kill] = scored.kills
    assert (kill.rule, kill.observed, kill.threshold) == (GROUPS, 2.0, 3.0)


def test_balanced_years_pass_and_the_result_is_stored(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, concentration=TERM)
    periods = _years(y2019=0.05, y2020=0.06, y2021=0.04)
    bound.bind(periods)
    recorded = bound.score(periods)
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["killed"] is False and result["kills"] == []
    found = result["concentration"]
    assert {key: found[key] for key in TERM} == TERM
    assert [group["group"] for group in found["groups"]] == ["2019", "2020", "2021"]
    assert [group["net"] for group in found["groups"]] == pytest.approx([0.05, 0.06, 0.04])
    assert found["total_net"] == pytest.approx(0.15)
    assert found["largest_share"] == pytest.approx(0.4)
    assert (found["largest_group"], found["positive_groups"]) == ("2020", 3)
    assert found["fired"] is False


def test_the_guard_reads_the_net_not_the_gross():
    # 2021 earns the same gross but trades more than all of it away at 5 bps a turn.
    periods = _years(y2019=0.05, y2020=0.05, y2021=0.05)
    periods = [
        row | {"turnover": 11.0 if row["period"].startswith("2021") else 0.0} for row in periods
    ]
    scored = _score(periods, max_share=0.9)
    assert scored.concentration.positive_groups == 2
    assert [kill.rule for kill in scored.kills] == [GROUPS]


@pytest.mark.parametrize("period", ["2019", "201901", "20190102", "2019-01-02", "2019Q1"])
def test_a_period_key_may_start_with_its_year(period):
    assert period_year(period) == "2019"


@pytest.mark.parametrize(
    "period",
    ["d01", "", "19-01-02", "20190", "0000-01-02", " 2019-01-02", "100001", "0001", "99990101"],
)
def test_a_period_key_without_a_year_is_refused(period):
    with pytest.raises(ScoringRefused) as refused:
        period_year(period)
    assert refused.value.code == "score_input_invalid"


def test_a_gate_score_with_yearless_periods_is_refused(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, concentration=TERM)
    bound.bind(WINNING)  # periods d00, d01, ...
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (400, "score_input_invalid")


@pytest.mark.parametrize(
    "change",
    [{"group": "month"}, {"max_share": 0.0}, {"max_share": 1.1}, {"min_positive_groups": 0}],
)
def test_a_malformed_guard_fails_closed(monkeypatch, change):
    enforce_gate_terms(monkeypatch)
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"concentration": TERM | change})
    assert refused.value.code == "scoring_terms_missing"
