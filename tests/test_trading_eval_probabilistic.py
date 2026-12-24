"""The probabilistic scorecard: hand-computed scores, breakdowns and point-in-time rules.

All data is synthetic. A point mass at ``c`` (every quantile or sample equal to ``c``) has a CRPS of
``|c - y|``, which keeps most of the arithmetic below short.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in ("tessera-trading-evaluation", "tessera-trading-forecast"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_evaluation import (  # noqa: E402
    CoMovement,
    EvaluationRefused,
    canonical_bytes,
    probabilistic_scorecard,
)
from tessera_trading_forecast.records import (  # noqa: E402
    QUANTILE_LEVELS,
    ForecastFile,
    ForecastRow,
    quantile_rows,
    rank_score_rows,
)
from tessera_trading_forecast.surprise import Outcome  # noqa: E402

MON, TUE = "2026-01-05T21:00:00Z", "2026-01-06T21:00:00Z"
KNOWN, NOW, LATER = "2026-01-12T21:00:00Z", "2026-01-31T00:00:00Z", "2026-02-02T00:00:00Z"
GROUPS = {"A": "large", "B": "large", "C": "small"}
RETURN_REFS = ("random_ranking", "lightgbm")
VARIANCE_REFS = ("long_run_average", "har")


def _quantiles(values, target="ret", horizon=1, as_of=MON):
    """``{instrument: c}`` as point masses, or ``{instrument: 23 values}``."""
    full = {k: v if isinstance(v, list | tuple) else [v] * 23 for k, v in values.items()}
    return quantile_rows(as_of, target, horizon, full)


def _samples(values, target="ret", horizon=1, as_of=MON):
    return [
        ForecastRow(as_of, name, target, horizon, "sample", str(i), value)
        for name, members in values.items()
        for i, value in enumerate(members)
    ]


def _file(producer, rows, as_of=MON, synthetic=True):
    return ForecastFile(producer, as_of, tuple(rows), synthetic=synthetic)


def _outcome(name, value, target="ret", horizon=1, as_of=MON, known_at=KNOWN, opens=None):
    return Outcome(as_of, name, target, horizon, value, known_at, opens)


def _heads(*files):
    """Every (target, horizon) in the files; anything else is left for the scorecard to refuse."""
    flat = [f for item in files for f in (item if isinstance(item, list) else [item])]
    return {head for f in flat if isinstance(f, ForecastFile) for head in f.heads()}


def _score(candidate, references, outcomes, **options):
    given = {
        "scored_at": NOW,
        "families": {"ret": "return", "var": "variance", "vol": "volatility"},
        "size_groups": GROUPS,
        "tail_thresholds": dict.fromkeys(_heads(candidate, references), 1.0),
        "evidence_class": "replay",
        **options,
    }
    return probabilistic_scorecard(candidate, references, outcomes, **given)


def _three(rows_of, candidate, no_skill, baseline, refs=RETURN_REFS, **options):
    """A candidate file and the two reference files, built by one row function."""
    return (
        _file("mine", rows_of(candidate, **options)),
        [
            _file(refs[0], rows_of(no_skill, **options)),
            _file(refs[1], rows_of(baseline, **options)),
        ],
    )


def _cell(record, target="ret", horizon=1, group="all"):
    found = [
        cell
        for cell in record["cells"]
        if (cell["target"], cell["horizon"], cell["size_group"]) == (target, horizon, group)
    ]
    assert len(found) == 1
    return found[0]


def _code(*args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        _score(*args, **kwargs)
    return error.value.code


SIMPLE = _three(_quantiles, {"A": 1.0}, {"A": 4.0}, {"A": 3.0})


# -- CRPS and the references ----------------------------------------------------------------


def test_crps_by_size_group_beside_both_references() -> None:
    mine, refs = _three(
        _quantiles,
        {"A": 1.0, "B": 2.0, "C": 3.0},
        {"A": 4.0, "B": 4.0, "C": 6.0},
        {"A": 2.0, "B": 0.0, "C": 4.0},
    )
    record = _score(mine, refs, [_outcome(name, 0.0) for name in "ABC"])
    assert [cell["size_group"] for cell in record["cells"]] == ["all", "large", "small"]

    large = _cell(record, group="large")
    assert large["producers"] == {
        "candidate": "mine",
        "no_skill": "random_ranking",
        "baseline": "lightgbm",
    }
    crps = large["metrics"]["crps"]
    # Large is A and B: (1 + 2)/2, (4 + 4)/2 and (2 + 0)/2.
    assert crps["candidate"] == pytest.approx(1.5)
    assert crps["no_skill"] == pytest.approx(4.0)
    assert crps["baseline"] == pytest.approx(1.0)
    assert crps["delta_vs_no_skill"] == pytest.approx(-2.5)
    assert crps["delta_vs_baseline"] == pytest.approx(0.5)
    assert crps["skill_vs_no_skill"] == pytest.approx(1 - 1.5 / 4)
    assert crps["skill_vs_baseline"] == pytest.approx(-0.5)

    everything = _cell(record)
    assert (everything["units"], large["units"], _cell(record, group="small")["units"]) == (3, 2, 1)
    # (1 + 2 + 3)/3 and (4 + 4 + 6)/3: over units, not over groups.
    assert everything["metrics"]["crps"]["candidate"] == pytest.approx(2.0)
    assert everything["metrics"]["crps"]["no_skill"] == pytest.approx(14 / 3)
    assert "qlike" not in everything["metrics"]


def test_sample_crps_and_tail_crps_by_hand() -> None:
    # Members {-2, 0, 2}, y = 3. Mean |x - y| = (5 + 3 + 1)/3 = 3; the nine ordered pairs sum to
    # 16, so CRPS = 3 - 16/18 = 19/9.
    # Tails beyond 1 map members to {-1, 0, 1} and y to 2: (3 + 2 + 1)/3 - 8/18 = 14/9.
    mine, refs = _three(_samples, {"A": [-2, 0, 2]}, {"A": [0, 0]}, {"A": [3, 3]})
    cell = _cell(_score(mine, refs, [_outcome("A", 3.0)]))
    assert set(cell["output_types"].values()) == {"sample"} and cell["same_output_type"]
    crps, tail = cell["metrics"]["crps"], cell["metrics"]["tail_crps"]
    assert crps["candidate"] == pytest.approx(19 / 9)
    assert (crps["no_skill"], crps["baseline"]) == (3.0, 0.0)
    assert tail["candidate"] == pytest.approx(14 / 9)
    # A point mass at 0 maps to 0, and y to 2.
    assert (tail["no_skill"], tail["threshold"]) == (2.0, 1.0)
    # A perfect reference leaves the ratio undefined; the delta still says how far off it is.
    assert crps["skill_vs_baseline"] is None
    assert crps["delta_vs_baseline"] == pytest.approx(19 / 9)


def test_tail_crps_ignores_the_centre_for_quantiles_too() -> None:
    # Everything within +-1 maps to 0, so the candidate's error of 0.5 there does not count.
    mine, refs = _three(_quantiles, {"A": 0.5}, {"A": -3.0}, {"A": 2.0})
    metrics = _cell(_score(mine, refs, [_outcome("A", 0.0)]))["metrics"]
    assert metrics["crps"]["candidate"] == pytest.approx(0.5)
    assert metrics["tail_crps"]["candidate"] == 0.0
    assert metrics["tail_crps"]["no_skill"] == pytest.approx(2.0)
    assert metrics["tail_crps"]["baseline"] == pytest.approx(1.0)


def test_cells_are_split_by_target_and_horizon() -> None:
    def rows(c):
        return (
            _quantiles({"A": c})
            + _quantiles({"A": 2 * c}, horizon=5)
            + _quantiles({"A": 3 * c}, target="other")
        )

    refs = [_file("random_ranking", rows(2.0)), _file("lightgbm", rows(4.0))]
    outcomes = [_outcome("A", 0.0), _outcome("A", 0.0, horizon=5), _outcome("A", 0.0, "other")]
    record = _score(
        _file("mine", rows(1.0)),
        refs,
        outcomes,
        families={"ret": "return", "other": "rank"},
        tail_thresholds={("ret", 1): 0.0, ("ret", 5): 1.5, ("other", 1): 9.0},
    )
    keys = [(c["target"], c["horizon"], c["size_group"]) for c in record["cells"]]
    assert keys == sorted(keys) and len(keys) == 6
    expected = {("ret", 1): (1.0, 1.0), ("ret", 5): (2.0, 0.5), ("other", 1): (3.0, 0.0)}
    for (target, horizon), (crps, tail) in expected.items():
        metrics = _cell(record, target, horizon)["metrics"]
        assert metrics["crps"]["candidate"] == pytest.approx(crps)
        assert metrics["tail_crps"]["candidate"] == pytest.approx(tail)


def test_size_groups_may_be_dated() -> None:
    def files(c):
        return [_file(p, _quantiles({"A": c}, as_of=t), t) for p in RETURN_REFS for t in (MON, TUE)]

    mine = [_file("mine", _quantiles({"A": c}, as_of=t), t) for c, t in ((1.0, MON), (3.0, TUE))]
    record = _score(
        mine,
        files(2.0),
        [_outcome("A", 0.0), _outcome("A", 0.0, as_of=TUE)],
        size_groups={MON: {"A": "small"}, TUE: {"A": "large"}},
    )
    assert _cell(record, group="small")["metrics"]["crps"]["candidate"] == pytest.approx(1.0)
    assert _cell(record, group="large")["metrics"]["crps"]["candidate"] == pytest.approx(3.0)
    assert _cell(record)["metrics"]["crps"]["candidate"] == pytest.approx(2.0)


@pytest.mark.parametrize("rows_of", [_quantiles, _samples])
@pytest.mark.parametrize("scale", [1e-9, 1.0, 1e9])
def test_a_crps_reference_perfect_but_for_rounding_has_no_skill_ratio(rows_of, scale) -> None:
    # The baseline is one float step from each outcome. The no-skill reference is wrong by one part
    # in 10^12, which is small but a real error. Both are beyond the tail threshold.
    y = {"A": 0.1 * scale, "B": -0.7 * scale, "C": 0.3 * scale}
    mine, refs = _three(
        rows_of,
        {name: [2 * v] * 23 for name, v in y.items()},
        {name: [v * (1 + 1e-12)] * 23 for name, v in y.items()},
        {name: [math.nextafter(v, math.inf)] * 23 for name, v in y.items()},
    )
    outcomes = [_outcome(name, v) for name, v in y.items()]
    record = _score(mine, refs, outcomes, tail_thresholds={("ret", 1): 0.05 * scale})
    for group in ("all", "large", "small"):
        for metric in ("crps", "tail_crps"):
            scores = _cell(record, group=group)["metrics"][metric]
            assert 0.0 < scores["baseline"] < 1e-15 * scale  # rounding only, but not 0
            assert scores["skill_vs_baseline"] is None
            assert scores["delta_vs_baseline"] == scores["candidate"] - scores["baseline"]
            expected = 1 - scores["candidate"] / scores["no_skill"]
            assert scores["skill_vs_no_skill"] == pytest.approx(expected)
            assert expected < -1e10


@pytest.mark.parametrize("rows_of", [_quantiles, _samples])
def test_one_huge_unit_does_not_hide_a_real_error_on_a_small_one(rows_of) -> None:
    # Every forecast of A = 1e12 is exact. Rounding there is about 0.01, far more than the errors on
    # B = 0.001, which are 50% to 200% and must still give a skill.
    y = {"A": 1e12, "B": 1e-3}
    mine, refs = _three(
        rows_of,
        {"A": [1e12] * 23, "B": [1.5e-3] * 23},
        {"A": [1e12] * 23, "B": [3e-3] * 23},
        {"A": [1e12] * 23, "B": [2e-3] * 23},
        target="var",
        refs=VARIANCE_REFS,
    )
    outcomes = [_outcome(name, v, "var") for name, v in y.items()]
    record = _score(mine, refs, outcomes, tail_thresholds={("var", 1): 0.0})
    metrics = _cell(record, "var")["metrics"]
    for metric in ("crps", "tail_crps"):
        assert metrics[metric]["skill_vs_no_skill"] == pytest.approx(0.75)
        assert metrics[metric]["skill_vs_baseline"] == pytest.approx(0.5)
    # Outcome over forecast is 2/3, 1/3 and 1/2.
    loss = {r: r - math.log(r) - 1 for r in (2 / 3, 1 / 3, 1 / 2)}
    skills = metrics["normalized_qlike"]
    assert skills["skill_vs_no_skill"] == pytest.approx(1 - loss[2 / 3] / loss[1 / 3])
    assert skills["skill_vs_baseline"] == pytest.approx(1 - loss[2 / 3] / loss[1 / 2])


def test_one_variance_with_a_large_logarithm_does_not_hide_a_real_error() -> None:
    # The limit is 64 epsilons times |log y|: 9.8e-12 for A = 1e-300, 1.4e-14 for B = 1. The
    # no-skill loss on B, for a forecast 1e-6 too high, is 5e-13: above its own limit, below the
    # mean limit.
    exact = {"A": 1e-300}
    mine, refs = _three(
        _quantiles,
        {**exact, "B": 2.0},
        {**exact, "B": 1 + 1e-6},
        {**exact, "B": 1.0},
        target="var",
        refs=VARIANCE_REFS,
    )
    outcomes = [_outcome("A", 1e-300, "var"), _outcome("B", 1.0, "var")]
    scores = _cell(_score(mine, refs, outcomes), "var")["metrics"]["normalized_qlike"]
    assert scores["no_skill"] == pytest.approx(2.5e-13, rel=0.01)
    assert scores["skill_vs_no_skill"] == 1 - scores["candidate"] / scores["no_skill"]
    assert scores["skill_vs_baseline"] is None


# -- QLIKE ----------------------------------------------------------------------------------


def test_qlike_of_a_variance_by_hand() -> None:
    # y = 2: log h + y/h, and y/h - log(y/h) - 1 for h = 2, 4 and 1.
    mine, refs = _three(
        _quantiles, {"A": 2.0}, {"A": 4.0}, {"A": 1.0}, refs=VARIANCE_REFS, target="var"
    )
    cell = _cell(_score(mine, refs, [_outcome("A", 2.0, "var")]), "var")
    assert cell["producers"]["no_skill"] == "long_run_average"
    assert cell["producers"]["baseline"] == "har"
    plain, normal = cell["metrics"]["qlike"], cell["metrics"]["normalized_qlike"]
    assert plain["candidate"] == pytest.approx(math.log(2) + 1)
    assert plain["no_skill"] == pytest.approx(math.log(4) + 0.5)
    assert plain["baseline"] == pytest.approx(2.0)
    assert "skill_vs_baseline" not in plain
    assert normal["candidate"] == pytest.approx(0.0, abs=1e-12)
    assert normal["no_skill"] == pytest.approx(math.log(2) - 0.5)
    assert normal["baseline"] == pytest.approx(1 - math.log(2))
    assert normal["skill_vs_no_skill"] == pytest.approx(1.0)
    assert plain["delta_vs_baseline"] == pytest.approx(normal["delta_vs_baseline"])


def test_qlike_of_a_spread_quantile_forecast_of_volatility_by_hand() -> None:
    # Volatility 1 at the twelve levels up to 0.5 and 3 at the eleven above it. Each quantile
    # stands for the levels nearest to it, so 1 covers levels up to 0.525, midway to 0.55.
    # The mean variance is 0.525 * 1 + 0.475 * 9 = 4.8, not the square of the mean (1.95).
    assert (QUANTILE_LEVELS[11], QUANTILE_LEVELS[12]) == (0.5, 0.55)
    mine, refs = _three(
        _quantiles,
        {"A": [1.0] * 12 + [3.0] * 11},
        {"A": 2.0},
        {"A": 1.0},
        refs=VARIANCE_REFS,
        target="vol",
    )
    metrics = _cell(_score(mine, refs, [_outcome("A", 2.0, "vol")]), "vol")["metrics"]
    assert metrics["qlike"]["candidate"] == pytest.approx(math.log(4.8) + 4 / 4.8)
    ratio = 4 / 4.8
    assert metrics["normalized_qlike"]["candidate"] == pytest.approx(ratio - math.log(ratio) - 1)
    assert metrics["qlike"]["no_skill"] == pytest.approx(math.log(4) + 1)


def test_volatility_is_squared_before_qlike_but_not_before_crps() -> None:
    # Samples {1, 3} have mean square 5 (not 2 squared); y = 2 becomes 4.
    mine, refs = _three(
        _samples, {"A": [1, 3]}, {"A": [2, 2]}, {"A": [1, 1]}, refs=VARIANCE_REFS, target="vol"
    )
    metrics = _cell(_score(mine, refs, [_outcome("A", 2.0, "vol")]), "vol")["metrics"]
    assert metrics["qlike"]["candidate"] == pytest.approx(math.log(5) + 4 / 5)
    assert metrics["qlike"]["no_skill"] == pytest.approx(math.log(4) + 1)
    assert metrics["qlike"]["baseline"] == pytest.approx(4.0)
    assert metrics["crps"]["candidate"] == pytest.approx(0.5)  # 1 - 2/4


@pytest.mark.parametrize("target", ["var", "vol"])
@pytest.mark.parametrize("scale", [1e-9, 1.0, 1e9])
def test_a_variance_reference_perfect_but_for_rounding_has_no_skill_ratio(target, scale) -> None:
    # The baseline is off by four machine epsilons, which leaves some losses at about 1e-15 and not
    # 0. The no-skill reference is 0.01% too high, which is a real error.
    y = {name: scale * (i + 1) / 7 for i, name in enumerate("ABCDEFGH")}
    mine, refs = _three(
        _quantiles,
        {name: 2 * v for name, v in y.items()},
        {name: 1.0001 * v for name, v in y.items()},
        {name: (1 + 2**-50) * v for name, v in y.items()},
        refs=VARIANCE_REFS,
        target=target,
    )
    outcomes = [_outcome(name, v, target) for name, v in y.items()]
    record = _score(mine, refs, outcomes, size_groups=dict.fromkeys(y, "large"))
    scores = _cell(record, target)["metrics"]["normalized_qlike"]
    assert 0.0 < scores["baseline"] < 1e-13  # rounding only, but not 0
    assert scores["skill_vs_baseline"] is None
    assert scores["delta_vs_baseline"] == scores["candidate"] - scores["baseline"]
    expected = 1 - scores["candidate"] / scores["no_skill"]
    assert scores["skill_vs_no_skill"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("forecast", "realized", "code"),
    [
        (1.0, 0.0, "realized_variance_invalid"),
        (1.0, -1.0, "realized_variance_invalid"),
        (0.0, 1.0, "variance_forecast_invalid"),
        (-1.0, 1.0, "variance_forecast_invalid"),
    ],
)
def test_impossible_variances_are_refused(forecast, realized, code) -> None:
    mine, refs = _three(
        _quantiles, {"A": forecast}, {"A": 1.0}, {"A": 1.0}, refs=VARIANCE_REFS, target="var"
    )
    assert _code(mine, refs, [_outcome("A", realized, "var")]) == code


# -- diagnostics ----------------------------------------------------------------------------


def test_pit_and_coverage_by_hand_for_quantiles() -> None:
    # The quantile at level t is t itself, so inside the grid the PIT of y is y.
    uniform = list(QUANTILE_LEVELS)
    names = {"A": 0.05, "B": 0.55, "C": 2.0}
    mine, refs = _three(
        _quantiles, {n: uniform for n in names}, {n: 0.0 for n in names}, {n: 9.0 for n in names}
    )
    cell = _cell(_score(mine, refs, [_outcome(n, y) for n, y in names.items()]))
    pit = cell["pit"]["candidate"]
    # 0.05 in bin 0, 0.55 in bin 5, and 2.0 beyond the last quantile in bin 9.
    assert pit["counts"] == [1, 0, 0, 0, 0, 1, 0, 0, 0, 1]
    assert (pit["units"], pit["expected"], pit["extrapolated"]) == (3, 0.3, 1)
    # Three bins at (1 - 0.3)^2 / 0.3 and seven at 0.3: 4.9 + 2.1 = 7.
    assert pit["chi_square"] == pytest.approx(7.0)
    # Every outcome is above a point mass at 0, and below one at 9.
    assert cell["pit"]["no_skill"]["counts"][-1] == 3
    assert cell["pit"]["baseline"]["counts"][0] == 3

    bands = cell["interval_coverage"]["candidate"]
    assert [band["nominal"] for band in bands] == [
        0.98, 0.95, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1,
    ]  # fmt: skip
    by_nominal = {band["nominal"]: band for band in bands}
    # [0.05, 0.95] holds 0.05 (its edge) and 0.55; [0.1, 0.9] only 0.55.
    assert by_nominal[0.9]["empirical"] == pytest.approx(2 / 3)
    assert (by_nominal[0.9]["below"], by_nominal[0.9]["above"]) == (0, 1)
    assert by_nominal[0.9]["mean_width"] == pytest.approx(0.9)
    assert by_nominal[0.8]["empirical"] == pytest.approx(1 / 3)
    assert (by_nominal[0.8]["below"], by_nominal[0.8]["above"]) == (1, 1)
    assert all(band["above"] == 3 for band in cell["interval_coverage"]["no_skill"])


def test_pit_and_coverage_by_hand_for_samples() -> None:
    # Twenty members 1..20: the level-t quantile is the ceil(20 t)-th, so the 90% band is
    # [1, 19] and the 10% band (0.45, 0.55) is [9, 11].
    members = [float(i) for i in range(20, 0, -1)]
    mine, refs = _three(_samples, {"A": members}, {"A": [0.0]}, {"A": [0.0]})
    cell = _cell(_score(mine, refs, [_outcome("A", 11.5)]))
    widths = {b["nominal"]: b["mean_width"] for b in cell["interval_coverage"]["candidate"]}
    assert (widths[0.9], widths[0.1]) == (18.0, 2.0)
    covered = {b["nominal"]: b["empirical"] for b in cell["interval_coverage"]["candidate"]}
    assert (covered[0.1], covered[0.2]) == (0.0, 1.0)  # the 20% band is [8, 12]
    # Mid-rank PIT (11 + 1/2)/21 = 0.548.
    pit = cell["pit"]["candidate"]
    assert pit["counts"].index(1) == 5
    assert pit["sample_members"] == {"min": 20, "max": 20}


# -- output types ---------------------------------------------------------------------------


def test_a_shared_output_type_is_preferred_and_a_mix_is_disclosed() -> None:
    both = _quantiles({"A": 1.0}) + _samples({"A": [5.0, 5.0]})
    outcome = [_outcome("A", 0.0)]
    refs = [_file(name, _samples({"A": [2.0]})) for name in RETURN_REFS]
    cell = _cell(_score(_file("mine", both), refs, outcome))
    assert cell["output_types"]["candidate"] == "sample" and cell["same_output_type"]
    assert cell["metrics"]["crps"]["candidate"] == pytest.approx(5.0)

    cell = _cell(_score(_file("mine", _quantiles({"A": 1.0})), refs, outcome))
    assert cell["output_types"] == {
        "candidate": "quantile",
        "no_skill": "sample",
        "baseline": "sample",
    }
    assert cell["same_output_type"] is False

    split = _quantiles({"A": 1.0}) + _samples({"B": [1.0]})
    refs = [_file(name, _samples({"A": [2.0], "B": [2.0]})) for name in RETURN_REFS]
    assert _code(_file("mine", split), refs, outcome) == "output_types_mixed"


def test_unequal_sample_counts_are_disclosed() -> None:
    # The same two-point distribution on {0, 2}, with 2, 4 and 2 members; y = 1.
    # Mean |x - y| = 1. Two members: 1 - 4/8 = 1/2; four: 1 - 16/32 = 1/2.
    # For B the baseline has 3 members {0, 0, 2}: 1 - 8/18 = 5/9.
    mine = _file("mine", _samples({"A": [0, 2], "B": [0, 2]}))
    refs = [
        _file("random_ranking", _samples({"A": [0, 2], "B": [0, 2]})),
        _file("lightgbm", _samples({"A": [0, 0, 2, 2], "B": [0, 0, 2]})),
    ]
    outcomes = [_outcome("A", 1.0), _outcome("B", 1.0)]
    cell = _cell(_score(mine, refs, outcomes))
    assert cell["sample_members"] == {
        "candidate": {"min": 2, "max": 2},
        "no_skill": {"min": 2, "max": 2},
        "baseline": {"min": 3, "max": 4},
    }
    assert cell["same_output_type"] is True and cell["same_sample_count"] is False
    assert cell["metrics"]["crps"]["candidate"] == pytest.approx(1 / 2)
    assert cell["metrics"]["crps"]["baseline"] == pytest.approx((1 / 2 + 5 / 9) / 2)

    assert _cell(_score(mine, [refs[0], _file("lightgbm", mine.rows)], outcomes))[
        "same_sample_count"
    ]
    # Quantiles have no sample count to compare.
    cell = _cell(_score(*SIMPLE, [_outcome("A", 0.0)]))
    assert (cell["sample_members"], cell["same_sample_count"]) == ({}, None)

    # Scored from quantiles, but co-movement still reads the samples, and says so itself.
    values = {"A": 0.0, "B": 0.0}
    files = [
        _file(name, _quantiles(values) + _samples({n: [0, 2] * k for n in values}))
        for name, k in (("mine", 1), ("random_ranking", 1), ("lightgbm", 2))
    ]
    cell = _cell(_score(files[0], files[1:], outcomes, co_movement=JOINT))
    assert cell["output_types"]["candidate"] == "quantile" and cell["same_sample_count"] is None
    assert cell["co_movement"]["sample_members"]["baseline"] == {"min": 4, "max": 4}
    assert cell["co_movement"]["same_sample_count"] is False


# -- co-movement ----------------------------------------------------------------------------

JOINT = CoMovement(joint_targets=("ret",), seed=11, draws=4, p=1.0)


def test_variogram_per_ordered_pair_by_hand() -> None:
    # Outcomes A = B = 1 and C = 3. Candidate members (0,0,0) and (2,2,2) never spread.
    # p = 1 over all three: pairs AB 0, AC 2, BC 2, so 2 (0 + 4 + 4) / 6 = 8/3. Large is A and
    # B alone: 0. The no-skill members spread A and B by 2: 2 * 4 / 2 = 4.
    mine, refs = _three(
        _samples,
        {"A": [0, 2], "B": [0, 2], "C": [0, 2]},
        {"A": [0, 2], "B": [2, 0], "C": [2, 4]},
        {"A": [1, 1], "B": [1, 1], "C": [3, 3]},
    )
    outcomes = [_outcome("A", 1.0), _outcome("B", 1.0), _outcome("C", 3.0)]
    record = _score(mine, refs, outcomes, co_movement=JOINT)
    everything = _cell(record)["co_movement"]
    assert everything["status"] == "scored" and everything["cross_sections"] == 1
    assert everything["variogram"]["candidate"] == pytest.approx(8 / 3)
    assert everything["variogram"]["baseline"] == 0.0
    assert everything["variogram"]["skill_vs_baseline"] is None
    portfolio = everything["random_portfolio_variogram"]
    assert portfolio["candidate"] > 0.0 and portfolio["baseline"] == pytest.approx(0.0, abs=1e-24)

    large = _cell(record, group="large")["co_movement"]
    assert large["variogram"]["candidate"] == 0.0
    assert large["variogram"]["no_skill"] == pytest.approx(4.0)
    assert large["variogram"]["skill_vs_no_skill"] == pytest.approx(1.0)
    # Two names: portfolios (u, 1-u) differ by (u_a - u_b)(x_A - x_B), and |x_A - x_B| = 2.
    rng = random.Random(11)
    draws = [2 * (2 * abs(rng.random() - rng.random())) ** 2 for _ in range(4)]
    assert large["random_portfolio_variogram"]["no_skill"] == pytest.approx(sum(draws) / 4)

    # One instrument has no pair, and that is said.
    assert _cell(record, group="small")["co_movement"] == {
        "status": "too_few_instruments",
        "cross_sections": 0,
        "excluded_single_instrument": 1,
    }


@pytest.mark.parametrize("p", [0.5, 1.0, 2.0])
@pytest.mark.parametrize("scale", [1e-9 / 3, 1 / 3, 1e9 / 3])
def test_a_reference_perfect_but_for_rounding_has_no_skill_ratio(p, scale) -> None:
    # The baseline repeats the outcomes plus one constant, which a variogram score cannot see.
    # The no-skill reference is wrong by one part in ten thousand, which is a real error.
    raw = {"A": 0.1234567, "B": 0.2718281, "C": -0.3333333, "D": 0.0577215, "E": -0.1618033}
    y = {name: value * scale for name, value in raw.items()}
    mine, refs = _three(
        _samples,
        {name: [3 * v, 0.0] for name, v in y.items()},
        {name: [v * 1.0001] * 2 for name, v in y.items()},
        {name: [v + 71.23 * scale, v + 134.56 * scale] for name, v in y.items()},
    )
    settings = CoMovement(("ret",), seed=11, draws=4, p=p)
    outcomes = [_outcome(name, v) for name, v in y.items()]
    options = {"size_groups": dict.fromkeys(y, "large"), "co_movement": settings}
    found = _cell(_score(mine, refs, outcomes, **options))["co_movement"]
    for metric in ("variogram", "random_portfolio_variogram"):
        scores = found[metric]
        assert 0.0 < scores["baseline"] < 1e-20 * scores["candidate"]
        assert scores["skill_vs_baseline"] is None
        assert scores["delta_vs_baseline"] == scores["candidate"] - scores["baseline"]
        expected = 1 - scores["candidate"] / scores["no_skill"]
        assert scores["skill_vs_no_skill"] == pytest.approx(expected)


def _co_movement_skills(y, no_skill, baseline, p):
    """Both scores of a cell, for ``{as_of: {name: value}}`` outcomes and one-member references."""
    names = sorted({name for day in y.values() for name in day})

    def files(producer, days):
        return [
            _file(producer, _samples({n: [v, v] for n, v in day.items()}, as_of=t), t)
            for t, day in days.items()
        ]

    mine = {t: {n: 5.0 * i * v for i, (n, v) in enumerate(day.items())} for t, day in y.items()}
    record = _score(
        files("mine", mine),
        files(RETURN_REFS[0], no_skill) + files(RETURN_REFS[1], baseline),
        [_outcome(n, v, as_of=t) for t, day in y.items() for n, v in day.items()],
        size_groups=dict.fromkeys(names, "large"),
        co_movement=CoMovement(("ret",), seed=11, draws=4, p=p),
    )
    found = _cell(record)["co_movement"]
    return found["variogram"], found["random_portfolio_variogram"]


@pytest.mark.parametrize("p", [0.01, 0.05, 0.5, 1.0, 2.0])
def test_tied_outcomes_keep_the_skill_of_an_imperfect_reference(p) -> None:
    # A and B are tied. A tie broken by rounding alone adds about (1e-14)^(2p) to the score, which
    # is 0.5 at p = 0.01. The no-skill reference keeps the tie and is wrong on C by half; the
    # baseline is right except for a tie broken by 0.001. Both errors are real.
    y = {"A": 0.1, "B": 0.1, "C": 0.3}
    wrong_c, broken_tie = {**y, "C": 0.45}, {**y, "B": 0.101}
    for scores in _co_movement_skills({MON: y}, {MON: wrong_c}, {MON: broken_tie}, p):
        for role in ("no_skill", "baseline"):
            expected = 1 - scores["candidate"] / scores[role]
            assert scores[f"skill_vs_{role}"] == pytest.approx(expected)


@pytest.mark.parametrize("p", [0.01, 0.05, 0.5, 1.0, 2.0])
def test_a_tie_broken_only_by_rounding_is_not_an_error(p) -> None:
    y = {"A": 0.1, "B": 0.1, "C": 0.3}
    nudged = {**y, "B": math.nextafter(0.1, 1.0)}
    shifted = {name: v + 7.7 for name, v in nudged.items()}
    found = _co_movement_skills({MON: y}, {MON: nudged}, {MON: shifted}, p)
    assert found[0]["no_skill"] > 0.0  # a portfolio score may also round to 0
    for scores in found:
        assert scores["skill_vs_no_skill"] is None and scores["skill_vs_baseline"] is None


@pytest.mark.parametrize("p", [0.01, 0.05, 0.5])
def test_one_member_that_breaks_a_tie_is_a_real_error(p) -> None:
    # Nine of the ten no-skill members keep the tie exactly, and exact ties have no rounding error.
    y = {"A": 0.1, "B": 0.1}
    mine, refs = _three(
        _samples,
        {"A": [0.1] * 10, "B": [0.4] * 10},
        {"A": [0.1] * 10, "B": [0.1] * 9 + [0.3]},
        {name: [v] * 10 for name, v in y.items()},
    )
    settings = CoMovement(("ret",), seed=11, draws=4, p=p)
    outcomes = [_outcome(name, v) for name, v in y.items()]
    scores = _cell(_score(mine, refs, outcomes, co_movement=settings))["co_movement"]["variogram"]
    expected = 1 - scores["candidate"] / scores["no_skill"]
    assert scores["skill_vs_no_skill"] == pytest.approx(expected)
    assert scores["skill_vs_baseline"] is None


def test_one_huge_cross_section_does_not_hide_a_real_error_on_a_small_one() -> None:
    # Rounding on Monday's outcomes near 1e12 exceeds all of Tuesday's values. The no-skill
    # reference is wrong on Tuesday; the baseline is one float step off on Monday only.
    monday, tuesday = {"A": 1e12, "B": 2e12, "C": 4e12}, {"A": 1e-3, "B": 2e-3, "C": 4e-3}
    y = {MON: monday, TUE: tuesday}
    wrong = {MON: monday, TUE: {**tuesday, "C": 6e-3}}
    rounded = {MON: {**monday, "C": math.nextafter(4e12, math.inf)}, TUE: tuesday}
    for scores in _co_movement_skills(y, wrong, rounded, 1.0):
        expected = 1 - scores["candidate"] / scores["no_skill"]
        assert scores["skill_vs_no_skill"] == pytest.approx(expected)
        assert scores["baseline"] > 0.0 and scores["skill_vs_baseline"] is None


def test_co_movement_uses_only_the_instruments_that_have_matured() -> None:
    mine, refs = _three(
        _samples,
        {"A": [0, 2], "B": [0, 2], "C": [0, 9]},
        {"A": [0, 2], "B": [2, 0], "C": [5, 5]},
        {"A": [1, 1], "B": [1, 1], "C": [3, 3]},
    )

    def record(late, known_at=LATER):
        outcomes = [_outcome("A", 1.0), _outcome("B", 1.0), _outcome("C", late, known_at=known_at)]
        return _score(mine, refs, outcomes, co_movement=JOINT)

    first = record(3.0)
    found = _cell(first)["co_movement"]
    # Only the pair A, B is left. The no-skill members spread it by 2: 2 * 2^2 / 2 = 4.
    assert (found["cross_sections"], found["excluded_single_instrument"]) == (1, 0)
    assert found["variogram"]["no_skill"] == pytest.approx(4.0)
    assert found["variogram"]["candidate"] == 0.0
    assert canonical_bytes(record(-50.0)) == canonical_bytes(first)
    assert _cell(record(3.0, KNOWN))["co_movement"]["variogram"]["candidate"] > 0.0


def test_co_movement_needs_a_declaration_and_joint_samples() -> None:
    values = {"A": [0, 1], "B": [0, 1]}
    mine, refs = _three(_samples, values, values, values)
    outcomes = [_outcome("A", 1.0), _outcome("B", 1.0)]
    undeclared = _cell(_score(mine, refs, outcomes))["co_movement"]
    assert undeclared == {"status": "samples_not_declared_joint"}

    cheap = CoMovement(("ret",), seed=1, draws=2, pairwise=False)
    assert "variogram" not in _cell(_score(mine, refs, outcomes, co_movement=cheap))["co_movement"]

    uneven = _file("mine", _samples({"A": [0, 1], "B": [0]}))
    assert _code(uneven, refs, outcomes, co_movement=JOINT) == "joint_samples_invalid"
    marginal = _file("mine", _quantiles({"A": 0.0, "B": 0.0}))
    assert _code(marginal, refs, outcomes, co_movement=JOINT) == "joint_samples_missing"
    typo = CoMovement(("rte",), seed=1)
    assert _code(mine, refs, outcomes, co_movement=typo) == "parameter_invalid"


@pytest.mark.parametrize(
    "options",
    [
        {"joint_targets": "ret", "seed": 1},
        {"joint_targets": (), "seed": 1},
        {"joint_targets": 5, "seed": 1},
        {"joint_targets": None, "seed": 1},
        {"joint_targets": (1, "ret"), "seed": 1},
        {"joint_targets": (["ret"],), "seed": 1},
        {"joint_targets": ("ret", " "), "seed": 1},
        {"joint_targets": ("ret",), "seed": 1, "pairwise": "no"},
        {"joint_targets": ("ret",), "seed": 1, "pairwise": 0},
        {"joint_targets": ("ret",), "seed": -1},
        {"joint_targets": ("ret",), "seed": 1, "draws": 0},
        {"joint_targets": ("ret",), "seed": 1, "p": 0.0},
        {"joint_targets": ("ret",), "seed": 1, "p": math.nan},
    ],
)
def test_co_movement_settings_are_checked(options) -> None:
    with pytest.raises(EvaluationRefused) as error:
        CoMovement(**options)
    assert error.value.code == "parameter_invalid"


# -- point in time --------------------------------------------------------------------------


def test_an_unmatured_outcome_is_counted_and_its_value_has_no_effect() -> None:
    names = {"A": 1.0, "B": 1.0, "C": 1.0}
    mine, refs = _three(_quantiles, names, names, names)

    def record(late):
        return _score(
            mine,
            refs,
            [
                _outcome("A", 0.0, known_at=NOW),  # matures exactly at the evaluation time
                _outcome("B", late, known_at=LATER),
                _outcome("Z", 0.0),  # nobody forecast it
                _outcome("A", 0.0, "unseen"),
            ],
        )

    first = record(1000.0)
    assert first["coverage_of_units"] == [
        {
            "target": "ret",
            "horizon": 1,
            "forecast_units": 3,
            "scored": 1,
            "excluded_unmatured": 1,
            "excluded_without_outcome": 1,
            "outcomes_without_distribution": 1,
            "rank_score_only": {"candidate": 0, "no_skill": 0, "baseline": 0},
        },
        {
            "target": "unseen",
            "horizon": 1,
            "forecast_units": 0,
            "scored": 0,
            "excluded_unmatured": 0,
            "excluded_without_outcome": 0,
            "outcomes_without_distribution": 1,
            "rank_score_only": {"candidate": 0, "no_skill": 0, "baseline": 0},
        },
    ]
    assert _cell(first)["units"] == 1
    assert first["scored_on"]["outcomes"] == 1
    assert canonical_bytes(record(-7.0)) == canonical_bytes(first)


def test_nothing_matured_gives_counts_and_no_cells() -> None:
    def record(value, threshold=1.0):
        late = [_outcome("A", value, known_at=LATER), _outcome("Z", value, known_at=LATER)]
        return _score(*SIMPLE, late, tail_thresholds={("ret", 1): threshold})

    first = record(0.0)
    assert first["cells"] == []
    counts = first["coverage_of_units"][0]
    assert counts["excluded_unmatured"] == 1
    assert counts["outcomes_without_distribution"] == 1  # Z, although it has not matured
    # The settings are on record before any outcome is, and only they change the bytes.
    assert first["parameters"]["families"] == {"ret": "return"}
    assert first["parameters"]["tail_thresholds"] == [
        {"target": "ret", "horizon": 1, "threshold": 1.0}
    ]
    assert canonical_bytes(record(1000.0)) == canonical_bytes(first)
    assert canonical_bytes(record(0.0, 2.0)) != canonical_bytes(first)


def test_the_parameters_list_every_threshold_in_order() -> None:
    def rows(c):
        ranks = rank_score_rows(MON, "ret", 5, {"A": 1.0})  # nothing to score, but a threshold
        return _quantiles({"A": c}, horizon=10) + _quantiles({"A": c}, "other") + ranks

    refs = [_file(name, rows(2.0)) for name in RETURN_REFS]
    given = {("ret", 10): 3.0, ("ret", 5): 2.0, ("other", 1): -0.0}
    families = {"ret": "return", "other": "rank", "unused": "variance"}
    options = {"families": families, "tail_thresholds": given}
    parameters = _score(_file("mine", rows(1.0)), refs, [], **options)["parameters"]
    assert parameters["families"] == {"other": "rank", "ret": "return"}
    found = [(t["target"], t["horizon"], t["threshold"]) for t in parameters["tail_thresholds"]]
    assert found == [("other", 1, 0.0), ("ret", 5, 2.0), ("ret", 10, 3.0)]
    given["ret", 5] = math.nan
    code = _code(_file("mine", rows(1.0)), refs, [], **options)
    assert code == "tail_threshold_invalid"


def test_leaky_outcomes_are_refused_even_when_unmatured_or_not_forecast() -> None:
    for known_at in (MON, "2026-01-02T21:00:00Z"):
        late = _outcome("A", 0.0, known_at=known_at)
        assert _code(*SIMPLE, [late]) == "outcome_not_after_forecast"
    assert _code(*SIMPLE, [_outcome("Z", 0.0, known_at=MON)]) == "outcome_not_after_forecast"
    early = _outcome("A", 0.0, known_at=LATER, opens="2026-01-05T20:59:59Z")
    assert _code(*SIMPLE, [early]) == "outcome_window_before_forecast"
    # A window that opens at the forecast's own as-of time is the normal case.
    assert _score(*SIMPLE, [_outcome("A", 0.0, opens=MON)])["cells"]


def test_a_forecast_from_after_the_evaluation_time_is_refused() -> None:
    outcome = [_outcome("A", 0.0)]
    assert _code(*SIMPLE, outcome, scored_at="2026-01-05T20:59:59Z") == "forecast_after_evaluation"
    mine, refs = SIMPLE
    future = _file("har", _quantiles({"A": 1.0}, as_of=LATER), LATER)
    assert _code(mine, [*refs, future], outcome) == "forecast_after_evaluation"
    assert _code(*SIMPLE, outcome, scored_at="2026-01-31") == "time_invalid"


# -- the same units, and other refusals -----------------------------------------------------


def test_every_producer_must_forecast_the_same_units() -> None:
    mine, (no_skill, baseline) = SIMPLE
    outcome = [_outcome("A", 0.0)]
    wider = _file("lightgbm", _quantiles({"A": 1.0, "B": 1.0}))
    assert _code(mine, [no_skill, wider], outcome) == "forecast_units_differ"
    assert _code(mine, [no_skill], outcome) == "no_distribution"
    ranked = _file("lightgbm", rank_score_rows(MON, "ret", 1, {"A": 1.0}))
    assert _code(mine, [no_skill, ranked], outcome) == "no_distribution"
    # A candidate cannot leave out a target or horizon that the references forecast.
    more = [
        _file(f.producer, [*f.rows, *_quantiles({"A": 1.0}, horizon=5)])
        for f in (no_skill, baseline)
    ]
    assert _code(mine, more, outcome) == "no_distribution"


def test_rank_scores_are_counted_not_scored() -> None:
    def rows(c):
        ranks = rank_score_rows(MON, "ret", 5, {"A": 1.0, "B": 2.0})
        return _quantiles({"A": c}) + rank_score_rows(MON, "ret", 1, {"A": 1.0, "B": 2.0}) + ranks

    refs = [_file(name, rows(2.0)) for name in RETURN_REFS]
    record = _score(_file("mine", rows(1.0)), refs, [_outcome("A", 0.0)])
    short, long = record["coverage_of_units"]
    assert short["rank_score_only"] == {"candidate": 1, "no_skill": 1, "baseline": 1}
    assert short["outcomes_without_distribution"] == 0
    assert (long["horizon"], long["rank_score_only"]["candidate"]) == (5, 2)
    assert {cell["horizon"] for cell in record["cells"]} == {1}
    # An outcome with only a rank score behind it has a forecast, but no distribution to score.
    record = _score(_file("mine", rows(1.0)), refs, [_outcome("A", 0.0), _outcome("B", 0.0)])
    assert record["coverage_of_units"][0]["outcomes_without_distribution"] == 1


def test_other_refusals_have_codes() -> None:
    mine, refs = SIMPLE
    outcome = [_outcome("A", 0.0)]
    har = _file("har", mine.rows)
    assert _code([], refs, outcome) == "forecast_invalid"
    assert _code(mine, ["x"], outcome) == "forecast_invalid"
    assert _code([mine, mine], refs, outcome) == "forecast_duplicate"
    assert _code([mine, har], refs, outcome) == "candidate_invalid"
    assert _code(_file("lightgbm", mine.rows), refs, outcome) == "candidate_is_reference"
    assert _code(mine, [*refs, har], outcome) == "reference_unexpected"
    assert _code(mine, refs, outcome * 2) == "outcome_duplicate"
    assert _code(mine, refs, [{"value": 0.0}]) == "outcome_invalid"
    assert _code(mine, refs, outcome, families={}) == "target_family_missing"
    assert _code(mine, refs, outcome, families={"ret": "x"}) == "target_family_unknown"
    assert _code(mine, refs, outcome, size_groups={}) == "size_group_missing"
    assert _code(mine, refs, outcome, size_groups={"A": "all"}) == "size_group_reserved"
    assert _code(mine, refs, outcome, tail_thresholds={}) == "tail_threshold_missing"
    for bad in (-1.0, math.nan):
        thresholds = {("ret", 1): bad}
        assert _code(mine, refs, outcome, tail_thresholds=thresholds) == "tail_threshold_invalid"
    assert _code(mine, refs, outcome, pit_bins=1) == "parameter_invalid"
    assert _code(mine, refs, outcome, evidence_class="mixed") == "evidence_class_invalid"
    huge, others = _three(_quantiles, {"A": 1.7e308}, {"A": 1.0}, {"A": 1.0})
    assert _code(huge, others, [_outcome("A", -1.7e308)]) == "score_undefined"
    extra = {("ret", 1): 1.0, ("ret", 5): 1.0}
    code = _code(mine, refs, outcome, tail_thresholds=extra)
    assert code == "tail_threshold_unexpected"


def test_a_band_too_wide_for_a_float_is_refused() -> None:
    # Every quantile and score is finite, but the outer bands are 2.4e308 wide.
    wide = [-1.2e308] + [0.0] * 21 + [1.2e308]
    mine, refs = _three(_quantiles, {"A": wide}, {"A": 1.0}, {"A": 1.0})
    detail = _refusal(mine, refs, [_outcome("A", 0.0)])
    assert detail.startswith("ret/h1, size group all: mine: the 0.98 band")


def test_a_mean_band_width_that_overflows_names_the_size_group() -> None:
    # Each outer band is a finite 1.6e308 wide; the sum over A and B is not. Their group "a"
    # sorts before "all", so it is the one refused.
    wide = [-0.8e308] + [0.0] * 21 + [0.8e308]
    ones = {"A": 1.0, "B": 1.0}
    mine, refs = _three(_quantiles, {"A": wide, "B": wide}, ones, ones)
    outcomes = [_outcome("A", 0.0), _outcome("B", 0.0)]
    detail = _refusal(mine, refs, outcomes, size_groups={"A": "a", "B": "a"})
    assert detail.startswith("ret/h1, size group a: mine: the 0.98 band")


def _refusal(*args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        _score(*args, **kwargs)
    assert error.value.code == "score_undefined"
    return error.value.detail


def test_a_cell_mean_that_overflows_is_refused() -> None:
    # Each CRPS is a finite 8e307; the sum of three is not.
    names = dict.fromkeys("ABC", 1.0)
    mine, refs = _three(_quantiles, dict.fromkeys("ABC", 8e307), names, names)
    detail = _refusal(mine, refs, [_outcome(name, 0.0) for name in names])
    assert detail.startswith("ret/h1, size group all: crps of candidate")


@pytest.mark.parametrize("pairwise", [True, False])
def test_a_co_movement_mean_that_overflows_is_refused(pairwise) -> None:
    # p = 1 and A - B = d, observed as 0. Per ordered pair the variogram is d^2; for portfolios
    # (u, 1 - u) and (v, 1 - v) the score is 2 (d (u - v))^2. Both are set to 8e307 on each day.
    rng = random.Random(11)
    share = 1.0 if pairwise else math.sqrt(2) * abs(rng.random() - rng.random())
    d = math.sqrt(8e307) / share
    days = [f"2026-01-0{i}T21:00:00Z" for i in (5, 6, 7)]

    def files(name, a):
        return [_file(name, _samples({"A": [a], "B": [0.0]}, as_of=t), t) for t in days]

    refs = [item for name in RETURN_REFS for item in files(name, 1.0)]
    outcomes = [_outcome(name, 0.0, as_of=t) for name in "AB" for t in days]
    settings = CoMovement(("ret",), seed=11, draws=1, p=1.0, pairwise=pairwise)
    detail = _refusal(files("mine", d), refs, outcomes, co_movement=settings)
    metric = "variogram" if pairwise else "random_portfolio_variogram"
    assert detail.startswith(f"ret/h1, size group all: {metric} of candidate")


def test_a_skill_ratio_that_overflows_is_refused() -> None:
    mine, refs = _three(_quantiles, {"A": 1e300}, {"A": 1.0}, {"A": 1e-300})
    detail = _refusal(mine, refs, [_outcome("A", 0.0)])
    assert detail.startswith("ret/h1, size group all: crps: skill_vs_baseline")


# -- the record -----------------------------------------------------------------------------


def test_bytes_do_not_depend_on_input_order() -> None:
    rng = random.Random(3)
    files, outcomes = {}, []
    for as_of in (MON, TUE):
        for producer in ("mine", *RETURN_REFS):
            rows = _samples({n: [rng.gauss(0, 1) for _ in range(9)] for n in "ABC"}, as_of=as_of)
            files.setdefault(producer, []).append(_file(producer, rows, as_of))
        outcomes += [_outcome(n, rng.gauss(0, 1), as_of=as_of) for n in "ABC"]
    refs = [*files["random_ranking"], *files["lightgbm"]]
    first = canonical_bytes(_score(files["mine"], refs, outcomes, co_movement=JOINT))
    again = _score(
        files["mine"][::-1],
        refs[::-1],
        outcomes[::-1],
        co_movement=JOINT,
        size_groups=dict(reversed(GROUPS.items())),
        scored_at="2026-01-31T01:00:00+01:00",  # the same moment
    )
    assert canonical_bytes(again) == first
    text = json.dumps(json.loads(first), sort_keys=True, separators=(",", ":"))
    assert text.encode("ascii") == first


def test_a_negative_zero_threshold_gives_the_same_bytes() -> None:
    first, second = (
        canonical_bytes(_score(*SIMPLE, [_outcome("A", 0.5)], tail_thresholds={("ret", 1): zero}))
        for zero in (0.0, -0.0)
    )
    assert first == second


def test_the_record_identifies_the_outcomes_and_size_groups() -> None:
    values = {"A": 1.0, "B": 1.0}
    mine, refs = _three(_quantiles, values, values, values)

    def scored_on(a=0.0, known_at=KNOWN, group="large", other="large"):
        outcomes = [_outcome("A", a, known_at=known_at), _outcome("B", 5.0, known_at=LATER)]
        groups = {"A": group, "B": other}
        return _score(mine, refs, outcomes, size_groups=groups)["scored_on"]

    def sha256(payload):
        text = json.dumps(payload, separators=(",", ":"))
        return hashlib.sha256(text.encode("ascii")).hexdigest()

    first = scored_on()
    assert first == {
        "outcomes": 1,
        "outcomes_sha256": sha256([["ret", 1, MON, "A", 0.0, KNOWN, None]]),
        "size_groups_sha256": sha256([[MON, "A", "large"]]),
    }
    # 2.0 is as far from the forecast as 0.0, so only the digest tells the two apart.
    for changed in (scored_on(a=2.0), scored_on(known_at="2026-01-13T21:00:00Z")):
        assert changed["outcomes_sha256"] != first["outcomes_sha256"]
        assert changed["size_groups_sha256"] == first["size_groups_sha256"]
    regrouped = scored_on(group="small")
    assert regrouped["size_groups_sha256"] != first["size_groups_sha256"]
    assert regrouped["outcomes_sha256"] == first["outcomes_sha256"]
    # B has not matured, so its group is not part of what was scored.
    assert scored_on(other="small") == first


def test_the_record_labels_itself() -> None:
    mine, refs = SIMPLE
    outcome = [_outcome("A", 0.0)]
    record = _score(mine, refs, outcome)
    assert (record["synthetic"], record["label"]) == (True, "synthetic")
    assert (record["evidence_class"], record["descriptive"]) == ("replay", True)
    assert record["scored_at"] == NOW
    assert record["forecasts"][0] == {
        "producer": "mine",
        "as_of": MON,
        "fingerprint": mine.fingerprint,
    }
    real = [_file(f.producer, f.rows, synthetic=False) for f in (mine, *refs)]
    assert "label" not in _score(real[0], real[1:], outcome)
    # One synthetic reference is enough to label the whole record.
    assert _score(real[0], [real[1], refs[1]], outcome)["synthetic"] is True


def test_the_rest_of_the_package_works_without_the_forecast_package() -> None:
    probe = f"""
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("tessera_trading_forecast", "tessera_stats"):
            raise ModuleNotFoundError("No module named " + repr(name), name=name)
sys.meta_path.insert(0, Block())
sys.path[:0] = [{str(ROOT / "packages" / "tessera-trading-evaluation" / "src")!r}]
import tessera_trading_evaluation as package
package.evaluation_views, package.build_record
assert not hasattr(package, "CoMovement") and not hasattr(package, "probabilistic_scorecard")
names = {{}}
exec("from tessera_trading_evaluation import *", names)
assert "build_record" in names and "CoMovement" not in names
for name in ("CoMovement", "probabilistic_scorecard"):
    try:
        getattr(package, name)
    except package.EvaluationRefused as error:
        print(error.code)
try:
    from tessera_trading_evaluation import probabilistic_scorecard
except ImportError:
    print("ImportError")
try:
    import tessera_trading_evaluation.probabilistic
except ImportError as error:
    print(error.name.split(".")[0])
"""
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.stdout.split() == [
        "forecast_package_absent",
        "forecast_package_absent",
        "ImportError",
        "tessera_trading_forecast",
    ], result.stderr[-2000:]


def test_a_tessera_stats_without_the_new_scores_is_a_coded_refusal() -> None:
    paths = [str(ROOT / "src")] + [
        str(ROOT / "packages" / name / "src")
        for name in ("tessera-trading-evaluation", "tessera-trading-forecast")
    ]
    probe = f"""
import sys
sys.path[:0] = {paths!r}
import tessera_stats.scoring
del tessera_stats.scoring.variogram_score
import tessera_trading_evaluation as package
assert not hasattr(package, "CoMovement")
try:
    package.probabilistic_scorecard
except package.EvaluationRefused as error:
    print(error)
"""
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.stdout.startswith("forecast_package_absent: "), result.stderr[-2000:]
    assert "variogram_score" in result.stdout
