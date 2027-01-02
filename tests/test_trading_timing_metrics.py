"""The timing metrics of the diagnostics scorecard (S26.2: IC, S26.3: book)."""

from __future__ import annotations

import dataclasses
import json
import re
import statistics
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
from tessera_trading_diagnostics import DiagnosticsRefused, Prereg, canonical_bytes  # noqa: E402
from tessera_trading_diagnostics import timing_book as tb  # noqa: E402
from tessera_trading_diagnostics import timing_ic as timing  # noqa: E402
from tessera_trading_panel import Shift, synth, synthesize  # noqa: E402

from tessera_stats.rank_ic import ic_by_lead  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
# A strong planted signal, so that one small panel separates it from a random ranking.
PREREG = Prereg.from_mapping(
    {**RAW, "panel_ic": 0.4, "half_lives": [5], "phis": [0.9], "seeds": [1], "ic_leads": [0, 1, 5]}
)
CONFIG = book.PlannerConfig(cost_bps_per_side=10)
SEEDS = range(40)
D1, D2, D3 = DAYS = ("2026-01-05", "2026-01-06", "2026-01-07")


@pytest.fixture(scope="module")
def cell_inputs():
    return timing.synthetic_inputs(
        PREREG, PREREG.cells[0], "favourable", config=CONFIG, limits=book.BookLimits()
    )


@pytest.fixture(scope="module")
def report(cell_inputs):
    return timing.timing_ic(PREREG, cell_inputs, floor_seeds=SEEDS)


def _state(period, *held):
    return book.BookState(period, tuple(book.Holding(*item) for item in held))


def _small(**changes):
    """Four names on three sessions. A and B enter on the first, C on the second."""
    fields = {
        "evidence": "synthetic",
        "sessions": DAYS,
        "scores": dict.fromkeys(DAYS, {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0}),
        "outcomes": {
            D1: {"A": 0.03, "B": 0.01, "C": -0.02, "D": -0.02},
            D2: {"A": -0.05, "B": 0.01, "C": 0.02, "D": 0.02},
            D3: {"A": 0.00, "B": 0.00, "C": 0.00, "D": 0.00},
        },
        "states": (
            _state(D1, ("A", 0.5, D1, 0), ("B", 0.5, D1, 0)),
            _state(D2, ("A", 0.2, D1, 1), ("B", 0.2, D1, 1), ("C", 0.4, D2, 0)),
        ),
    }
    return timing.TimingInputs(**{**fields, **changes})


def test_ic_by_lead_is_the_core_function_at_the_registered_leads(cell_inputs, report):
    assert [row.lead for row in report.by_lead] == [0, 1, 5]
    for row in report.by_lead:
        direct = ic_by_lead(cell_inputs.scores, cell_inputs.outcomes, row.lead)
        assert row.mean == direct.mean
        assert (row.days, row.skipped) == (len(direct.series.days), len(direct.series.skipped))


def test_ic_by_lead_counts_a_session_without_outcomes_as_a_step():
    base = _small()
    gap = _small(outcomes={D1: base.outcomes[D1], D3: base.outcomes[D1]})
    assert set(gap.outcomes) == set(DAYS)
    direct = ic_by_lead({D1: base.scores[D1]}, gap.outcomes, 2)
    assert [day.day for day in direct.series.days] == [D1]


def test_stale_score_ic_weights_each_age_by_its_share_of_the_book():
    result = timing.stale_score_ic(_small())
    fresh, aged = result.by_holding
    # Shares: age 0 is all of the first book and half of the second.
    assert (fresh.holding_sessions, fresh.share) == (0, pytest.approx((1.0 + 0.5) / 2))
    assert (aged.holding_sessions, aged.share) == (1, pytest.approx((0.0 + 0.5) / 2))
    # Age 0: entry ranks A > B > C, returns A 0.03, C 0.02, B 0.01 -> Spearman 0.5.
    assert (fresh.pairs, fresh.ic) == (3, pytest.approx(0.5))
    # Age 1: over the whole holding A made -0.02 and B 0.02, so the order is reversed.
    assert (aged.pairs, aged.ic) == (2, pytest.approx(-1.0))
    assert result.share_covered == pytest.approx(1.0)
    assert result.value == pytest.approx(0.75 * 0.5 - 0.25 * 1.0)


@pytest.mark.parametrize("sign", [1, -1])
def test_stale_score_ic_of_a_perfect_or_reversed_score_is_one_or_minus_one(sign):
    scores = _small().scores
    outcomes = {day: {n: sign * v / 100 for n, v in row.items()} for day, row in scores.items()}
    result = timing.stale_score_ic(_small(outcomes=outcomes))
    assert [row.ic for row in result.by_holding] == pytest.approx([sign, sign])
    assert result.value == pytest.approx(sign)


def test_stale_score_ic_reads_the_entry_score_and_not_a_later_one():
    scores = dict(_small().scores)
    assert timing.stale_score_ic(
        _small(scores={**scores, D3: {"A": -9.0}})
    ) == timing.stale_score_ic(_small())
    flipped = _small(scores={**scores, D1: {"A": 3.0, "B": 4.0, "C": 2.0, "D": 1.0}})
    assert timing.stale_score_ic(flipped).by_holding[1].ic == pytest.approx(1.0)


def test_stale_score_ic_leaves_out_and_counts_a_holding_with_a_missing_outcome():
    outcomes = dict(_small().outcomes)
    outcomes[D2] = {name: value for name, value in outcomes[D2].items() if name != "B"}
    result = timing.stale_score_ic(_small(outcomes=outcomes))
    aged = result.by_holding[1]
    assert (aged.pairs, aged.unmatched, aged.ic) == (1, 1, None)
    assert result.share_covered == pytest.approx(0.75)
    assert result.value == result.by_holding[0].ic


def test_stale_score_ic_of_an_empty_book_is_undefined_not_zero():
    result = timing.stale_score_ic(_small(states=()))
    assert result.value is None and result.by_holding == () and result.share_covered == 0.0


def test_ic_shares_come_from_the_replayed_book(cell_inputs, report):
    states = cell_inputs.states
    assert [state.period for state in states] == list(cell_inputs.sessions)
    rows = report.stale_score.result.by_holding
    assert len(rows) > 5  # the buffer keeps names, so the book has many ages
    assert sum(row.share for row in rows) == pytest.approx(1.0)
    invested = [state for state in states if state.holdings]
    for row in rows:
        shares = [s.share_by_holding_sessions().get(row.holding_sessions, 0) for s in invested]
        assert row.share == pytest.approx(statistics.fmean(shares))


def test_ic_book_states_are_the_plans_own_next_states():
    market = book.MarketInputs(dollar_volume=dict.fromkeys("ABCD", 1e6))
    ranks = [dict(zip("ABCD", order, strict=True)) for order in ((4, 3, 2, 1), (1, 2, 3, 4))]
    tape = [
        book.ReplayPeriod(day, dict.fromkeys("ABCD", 10.0), market, scores)
        for day, scores in zip(DAYS, (ranks[0], ranks[1], ranks[0]), strict=True)
    ]
    result = book.replay_book(tape, CONFIG, book.BookLimits())
    states = timing.book_states(result)
    assert states == tuple(record.plan.next_state for record in result.records)
    broken = dataclasses.replace(result, book=book.BookState())
    with pytest.raises(DiagnosticsRefused, match="replay_inconsistent"):
        timing.book_states(broken)


def test_random_ic_floor_is_near_zero_and_the_planted_ic_by_lead_is_above_it(report):
    floors = [row.floor for row in report.by_lead] + [report.stale_score.floor]
    for floor in floors:
        assert floor.seeds == tuple(SEEDS) and len(floor.values) == len(SEEDS)
        # Three standard errors of the mean over the rankings.
        assert abs(floor.mean) < 3 * statistics.stdev(floor.values) / len(SEEDS) ** 0.5
        assert floor.q05 < 0 < floor.q95
    assert report.by_lead[0].mean > report.by_lead[0].floor.q95
    assert report.by_lead[0].mean > report.by_lead[-1].mean  # the planted signal decays
    # The stale-score IC of one small panel is too noisy to assert that it clears its floor.


def test_ic_report_is_deterministic_and_labelled_synthetic(cell_inputs, report):
    again = timing.synthetic_inputs(
        PREREG, PREREG.cells[0], "favourable", config=CONFIG, limits=book.BookLimits()
    )
    assert again == cell_inputs
    mapping = report.to_mapping()
    repeat = timing.timing_ic(PREREG, again, floor_seeds=SEEDS).to_mapping()
    assert canonical_bytes(repeat) == canonical_bytes(mapping)
    assert mapping["evidence"] == "synthetic" and mapping["diagnostic_only"] is True
    assert mapping["prereg_digest"] == PREREG.digest
    assert not {"verdict", "passed", "selected", "horizon"} & set(mapping)
    other = timing.timing_ic(PREREG, again, floor_seeds=range(100, 140))
    assert other.by_lead[0].mean == report.by_lead[0].mean
    assert other.by_lead[0].floor.values != report.by_lead[0].floor.values


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"evidence": "real"}, "not_synthetic"),
        ({"sessions": ()}, "timing_input_invalid"),
        ({"sessions": (D2, D1, D3)}, "timing_input_invalid"),
        ({"scores": {}}, "timing_input_invalid"),
        ({"scores": {"2026-02-02": {"A": 1.0}}}, "timing_input_invalid"),
        ({"scores": {D1: {"A": float("nan")}}}, "timing_input_invalid"),
        ({"scores": {D1: {"A": True}}}, "timing_input_invalid"),
        ({"scores": {D1: [1.0]}}, "timing_input_invalid"),
        ({"outcomes": {D1: {"A": "1"}}}, "timing_input_invalid"),
        ({"outcomes": None}, "timing_input_invalid"),
        ({"states": (book.BookState(),)}, "timing_input_invalid"),
        ({"states": (_state(D2), _state(D1))}, "timing_input_invalid"),
        ({"states": (_state(D3, ("A", 0.5, D1, 1)),)}, "holding_age_inconsistent"),
        ({"states": (_state(D1, ("A", 0.5, D1, 1)),)}, "holding_age_inconsistent"),
        ({"states": (_state(D1, ("Z", 0.5, D1, 0)),)}, "entry_score_missing"),
    ],
)
def test_malformed_ic_input_is_refused(changes, code):
    with pytest.raises(DiagnosticsRefused) as caught:
        _small(**changes)
    assert caught.value.code == code


def test_ic_run_refuses_bad_seeds_a_short_calendar_and_an_unregistered_cell():
    with pytest.raises(TypeError):
        timing.timing_ic(PREREG, _small())  # the floor seeds have no default
    for seeds in (range(5), [1] * 20, [*range(19), 1.5], [*range(2, 21), True]):
        with pytest.raises(DiagnosticsRefused, match="floor_seeds_invalid"):
            timing.timing_ic(PREREG, _small(), floor_seeds=seeds)
    with pytest.raises(DiagnosticsRefused, match="timing_input_invalid"):
        timing.timing_ic(PREREG, _small(), floor_seeds=SEEDS)  # lead 5 on three sessions
    cell = dataclasses.replace(PREREG.cells[0], seed=99)
    with pytest.raises(DiagnosticsRefused, match="cell_not_registered"):
        timing.synthetic_inputs(PREREG, cell, "favourable", config=CONFIG, limits=book.BookLimits())


# -- book metrics (S26.3) -------------------------------------------------------------------

REVERSAL = (Shift("signal_loading", 60, 2.0, 30),)
PROXY = {"name": "stand-in", "definition": "what stands in for the planted quantity"}
ALPHA = {"A": 0.03, "B": 0.01, "C": -0.01, "D": -0.03}  # centred; the best two average 0.02


def _hand_book(**changes):
    """Four names, five sessions, and the planted alpha reversed from the third.

    The book holds A and B, then half of it turns round on the fourth, and all on the fifth."""
    days = tuple(f"2026-01-0{n}" for n in range(5, 10))
    loading = (1.0, 1.0, -1.0, -1.0, -1.0)
    top, mixed, bottom = {"A": 0.5, "B": 0.5}, {"A": 0.5, "D": 0.5}, {"C": 0.5, "D": 0.5}
    fields = {
        "evidence": "synthetic",
        "sessions": days,
        "universe": dict.fromkeys(days, tuple("ABCD")),
        "planted": {
            day: {name: sign * alpha for name, alpha in ALPHA.items()}
            for day, sign in zip(days, loading, strict=True)
        },
        "universe_returns": (0.0, 0.01, 0.0, 0.0, 0.0),
        "loading": loading,
        "onsets": (days[2],),
        "top_fraction": 0.5,
        "book": tb.BookPath(
            dict(zip(days, (top, top, top, mixed, bottom), strict=True)),
            (-0.001, 0.03, 0.02, -0.02, -0.001),
        ),
        "floor": tb.BookPath(
            dict.fromkeys(days, dict.fromkeys("ABCD", 0.25)), (-0.001, 0.01, 0.0, 0.0, 0.0)
        ),
    }
    return tb.BookTimingInputs(**{**fields, **changes})


def _lagged(panel, lag):
    """The planted signal, turned round ``lag`` sessions after the planted loading is."""
    loading = [item["loading_multiplier"] for item in panel.truth["state"]["schedule"]]
    sign = {
        day: 1 if loading[max(0, index - lag)] > 0 else -1
        for index, day in enumerate(panel.sessions)
    }
    return {
        day: {name: sign[day] * value for name, value in row.items()}
        for day, row in timing.signal_scores(panel).items()
    }


@pytest.fixture(scope="module")
def shifted_panel():
    return synthesize(PREREG.synth_spec(PREREG.cells[0], "favourable", REVERSAL))


@pytest.fixture(scope="module")
def lagged_inputs(shifted_panel):
    return {
        lag: tb.book_inputs_from_panel(
            shifted_panel, _lagged(shifted_panel, lag), config=CONFIG, limits=book.BookLimits()
        )
        for lag in (0, 8, 1000)  # 1000: never turns round
    }


def test_capture_ratio_is_net_alpha_over_planted_alpha():
    inputs = _hand_book()
    result = tb.capture_ratio(inputs, inputs.book)
    # Net returns sum to 0.028; the universe made 0.01 while the book was fully invested.
    assert result.net_alpha == pytest.approx(0.028 - 0.01)
    assert result.planted_alpha == pytest.approx(4 * 0.02)  # the last session earns nothing yet
    assert result.held_alpha == pytest.approx(0.02 + 0.02 - 0.02 + 0.0)
    assert result.value == pytest.approx(0.018 / 0.08)


def test_capture_ratio_takes_the_universe_off_the_invested_share_only():
    base = _hand_book()
    half = {day: {n: w / 2 for n, w in row.items()} for day, row in base.book.weights.items()}
    inputs = _hand_book(book=tb.BookPath(half, base.book.net_returns))
    assert tb.capture_ratio(inputs, inputs.book).net_alpha == pytest.approx(0.028 - 0.005)


def test_capture_ratio_without_planted_alpha_is_undefined_not_zero():
    days = _hand_book().sessions
    inputs = _hand_book(planted=dict.fromkeys(days, dict.fromkeys("ABCD", 0.0)))
    assert tb.capture_ratio(inputs, inputs.book).value is None
    latency = tb.response_latency(inputs, inputs.book)
    assert (latency.value, latency.undefined) == (None, 1)


def test_response_latency_counts_sessions_from_the_onset_to_the_response():
    inputs = _hand_book()
    result = tb.response_latency(inputs, inputs.book)
    # Exposure from the onset: -1, 0, 1 against a level of half the baseline of 1.
    (row,) = result.by_onset
    assert (row.status, row.latency, row.window, row.level) == ("responded", 2, 3, 0.5)
    assert (result.value, result.responded, result.censored) == (2.0, 1, 0)


def test_response_latency_of_a_book_that_never_responds_is_a_censored_lower_bound():
    base = _hand_book()
    stuck = dict.fromkeys(base.sessions, {"A": 0.5, "B": 0.5})
    inputs = _hand_book(book=tb.BookPath(stuck, base.book.net_returns))
    result = tb.response_latency(inputs, inputs.book)
    assert (result.value, result.responded, result.censored) == (3.0, 0, 1)
    assert result.by_onset[0].latency is None


def test_response_latency_stops_searching_when_the_signal_turns_back():
    inputs = _hand_book(loading=(1.0, 1.0, -1.0, -1.0, 1.0))
    (row,) = tb.response_latency(inputs, inputs.book).by_onset
    assert (row.status, row.window) == ("censored", 2)


def test_response_latency_without_an_onset_or_a_baseline_is_undefined():
    none = _hand_book(onsets=())
    assert tb.response_latency(none, none.book) == tb.ResponseLatency(None, 0, 0, 0, ())
    wrong = dict.fromkeys(none.sessions, {"C": 0.5, "D": 0.5})
    inputs = _hand_book(book=tb.BookPath(wrong, none.book.net_returns))
    result = tb.response_latency(inputs, inputs.book)
    assert (result.value, result.undefined) == (None, 1)


def test_capture_and_latency_floors_are_the_do_nothing_book_on_the_same_terms():
    inputs = _hand_book()
    report = tb.timing_book(PREREG, inputs)
    floor = report.capture_ratio.floor
    assert floor.planted_alpha == report.capture_ratio.result.planted_alpha
    # It holds the universe, so all it adds is the cost of being built.
    assert floor.value == pytest.approx(-0.001 / 0.08)
    assert report.capture_ratio.mean_excess == pytest.approx((0.028 - 0.009) / 5)
    # The floor has to reach the book's level, and its own exposure is always zero.
    late = report.response_latency.floor
    assert (late.value, late.censored) == (3.0, 1)
    assert late.by_onset[0].level == report.response_latency.result.by_onset[0].level


def test_capture_and_latency_inputs_come_from_the_books_own_replay(shifted_panel, lagged_inputs):
    inputs = lagged_inputs[0]
    sessions = shifted_panel.sessions[:-2]
    scores = _lagged(shifted_panel, 0)
    tape = [s for s in timing._tape(shifted_panel, sessions, scores) if s.market.dollar_volume]
    assert inputs.sessions == tuple(step.period for step in tape)
    replay = book.replay_book(tape, CONFIG, book.BookLimits())
    assert inputs.book.net_returns == replay.net_returns
    assert tuple(inputs.book.weights.values()) == replay.weights
    floor = book.run_do_nothing(
        book.benchmark_weights(tape[0].market.dollar_volume),
        book.market_periods(tape),
        cost_bps_per_side=10,
    )
    assert inputs.floor.net_returns == floor.net_returns
    assert inputs.onsets == (shifted_panel.sessions[60],)


def test_planted_alpha_for_capture_uses_the_generators_scale(shifted_panel):
    assert tb.PLANTED_NAME_VOL == synth._NAME_VOL
    before, after = shifted_panel.sessions[59:61]
    planted = tb.planted_alpha(shifted_panel, (before, after))
    for day, sign in ((before, 1), (after, -1)):
        view = shifted_panel.view(day)
        for name, value in planted[day].items():
            signal = view.number(name, "signal", day)
            assert value == pytest.approx(sign * 0.015 * 0.4 * signal)


def test_a_slower_book_has_a_longer_latency_and_holds_less_to_capture(lagged_inputs):
    fast, slow, never = (tb.timing_book(PREREG, lagged_inputs[lag]) for lag in (0, 8, 1000))
    latencies = [r.response_latency.result for r in (fast, slow, never)]
    assert latencies[0].value < latencies[1].value < latencies[2].value
    assert latencies[2].censored == 1 and latencies[2].value == 30
    held = [r.capture_ratio.result.held_alpha for r in (fast, slow, never)]
    assert held[0] > held[1] > held[2]
    assert fast.capture_ratio.result.value > fast.capture_ratio.floor.value


def test_capture_and_latency_are_synthetic_only_unless_a_proxy_is_declared():
    report = tb.timing_book(PREREG, _hand_book()).to_mapping()
    only = {"evidence": "synthetic", "scope": "synthetic_only", "proxy": None}
    assert report["capture_ratio"]["scope"] == report["response_latency"]["scope"] == only
    declared = Prereg.from_mapping({**PREREG.to_mapping(), "capture_ratio_proxy": PROXY})
    other = tb.timing_book(declared, _hand_book()).to_mapping()
    assert other["capture_ratio"]["scope"] == {
        "evidence": "synthetic",
        "scope": "proxy_declared",
        "proxy": PROXY,
    }
    assert other["response_latency"]["scope"] == only  # each metric needs its own
    assert other["capture_ratio"]["result"] == report["capture_ratio"]["result"]


def test_capture_and_latency_report_is_deterministic_and_carries_no_verdict():
    def run():
        inputs = tb.synthetic_book_inputs(
            PREREG,
            PREREG.cells[0],
            "favourable",
            REVERSAL,
            config=CONFIG,
            limits=book.BookLimits(),
        )
        return tb.timing_book(PREREG, inputs).to_mapping()

    mapping = run()
    assert canonical_bytes(run()) == canonical_bytes(mapping)
    assert mapping["evidence"] == "synthetic" and mapping["diagnostic_only"] is True
    assert mapping["prereg_digest"] == PREREG.digest
    text = canonical_bytes(mapping).decode()
    assert not re.search("verdict|passed|selected|horizon", text)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"evidence": "real"}, "not_synthetic"),
        ({"sessions": ("2026-01-05",)}, "timing_input_invalid"),
        ({"universe": {}}, "timing_input_invalid"),
        ({"planted": {}}, "timing_input_invalid"),
        ({"universe_returns": (0.0,)}, "timing_input_invalid"),
        ({"loading": (1.0, 1.0, -1.0, -1.0, float("nan"))}, "timing_input_invalid"),
        ({"top_fraction": 0}, "timing_input_invalid"),
        ({"onsets": ("2026-01-08",)}, "onset_not_a_reversal"),
        ({"onsets": ("2026-01-05",)}, "onset_not_a_reversal"),
        ({"onsets": ("2026-02-02",)}, "onset_outside_book"),
        ({"book": None}, "timing_input_invalid"),
        ({"floor": tb.BookPath({}, (0.0,) * 5)}, "timing_input_invalid"),
    ],
)
def test_malformed_capture_or_latency_input_is_refused(changes, code):
    with pytest.raises(DiagnosticsRefused) as caught:
        _hand_book(**changes)
    assert caught.value.code == code


def test_capture_and_latency_refuse_real_panels_early_scores_and_unregistered_cells(
    shifted_panel,
):
    options = {"config": CONFIG, "limits": book.BookLimits()}
    real = dataclasses.replace(shifted_panel, label=None, truth=None)
    with pytest.raises(DiagnosticsRefused, match="not_synthetic"):
        tb.book_inputs_from_panel(real, {}, **options)
    for scores in ({}, {shifted_panel.sessions[0]: {"A": 1.0}}):
        with pytest.raises(DiagnosticsRefused, match="timing_input_invalid"):
            tb.book_inputs_from_panel(shifted_panel, scores, **options)
    cell = dataclasses.replace(PREREG.cells[0], seed=99)
    with pytest.raises(DiagnosticsRefused, match="cell_not_registered"):
        tb.synthetic_book_inputs(PREREG, cell, "favourable", (), **options)


def test_the_books_edge_at_other_costs():
    def code(*args):
        with pytest.raises(DiagnosticsRefused) as caught:
            tb.book_cost_sensitivity(*args)
        return caught.value.code

    base = _hand_book()
    assert code(base) == "timing_input_invalid"
    weights, net = base.book.weights, base.book.net_returns
    inputs = _hand_book(
        book=tb.BookPath(
            weights, net, (0.0, 0.03, 0.02, -0.01, 0.0), (1.0, 0.0, 0.0, 0.0, 1.0), "sum_abs"
        ),
        floor=tb.BookPath(base.floor.weights, base.floor.net_returns, (0.0, 0.01, 0.0, 0.0, 0.0)),
    )
    found = tb.book_cost_sensitivity(inputs)
    assert [point["bps_per_side"] for point in found["points"]] == [5.0, 10.0, 20.0]
    # .04 - .01 above the floor, on 2 units traded.
    assert found["break_even"]["status"] == "ok"
    assert found["break_even"]["bps_per_side"] == pytest.approx(150.0)
    assert found["points"][1]["mean_excess"] == pytest.approx((0.03 - 0.002) / 5)
    edges = tb.book_cost_sensitivity(inputs, (149, 151))["points"]
    assert [point["positive_edge"] for point in edges] == [True, False]
    for grid in ((), (-1.0,), (5, 5), (float("nan"),)):
        assert code(inputs, grid) == "cost_invalid"


def test_costs_of_a_replayed_book_agree_with_its_own():
    inputs = tb.synthetic_book_inputs(
        PREREG,
        PREREG.cells[0],
        "favourable",
        REVERSAL,
        config=CONFIG,
        limits=book.BookLimits(),
    )
    (point,) = tb.book_cost_sensitivity(inputs, [CONFIG.cost_bps_per_side])["points"]
    # The same trades at the book's own cost, against a floor that pays nothing.
    excess = [
        net - gross
        for net, gross in zip(inputs.book.net_returns, inputs.floor.gross_returns, strict=True)
    ]
    assert point["mean_excess"] == pytest.approx(statistics.fmean(excess))
    assert point["return_ratio"] == pytest.approx(
        statistics.fmean(excess) / statistics.stdev(excess)
    )
