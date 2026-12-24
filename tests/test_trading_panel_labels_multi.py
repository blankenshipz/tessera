"""Trading panel: labels over several sessions, their maturity and their non-overlapping streams.

Expected numbers are recomputed here from the hand-built panel's raw prices, without the
package's own arithmetic. Horizon 1 is compared with ``build_labels`` for exact equality.
"""

from __future__ import annotations

import math
import statistics
import sys
from dataclasses import fields, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in ("tessera-trading-panel", "tessera-trading-historicaldata"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import (  # noqa: E402
    BetaRule,
    FinalReturn,
    FrozenLabel,
    Label,
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    SynthSpec,
    UniverseRule,
    build_labels,
    build_multi_label_series,
    build_multi_labels,
    freeze_label,
    freeze_labels,
    label_correction,
    planted_final_returns,
    split_streams,
    stream_index,
    synthesize,
)
from tessera_trading_panel import labels_multi as multi_module  # noqa: E402

NAMES = ("AAA", "BBB", "CCC")
SHARES = {"AAA": 3000, "BBB": 2000, "CCC": 1000}
COUNT = 40
T = 25  # the decision session; the five-session window is open(26) -> open(31)
RULES = {
    "universe_rule": UniverseRule(size=3, window=5, min_observations=3, lookback=10),
    "beta_rule": BetaRule(window=20, min_observations=10, lookback=25),
}
TICK = timedelta(microseconds=1)
SETTLE = timedelta(days=90)


def _calendar(count: int) -> list[SessionStamp]:
    day, out = date(2026, 1, 5), []
    while len(out) < count:
        if day.weekday() < 5:
            known = datetime.combine(day + timedelta(days=1), time(1), UTC)
            out.append(SessionStamp(day.isoformat(), known))
        day += timedelta(days=1)
    return out


STAMPS = _calendar(COUNT)
DAYS = [stamp.session for stamp in STAMPS]
OPENS = {
    n: [100 + 10 * k + 3 * math.sin(i * (k + 1.3)) for i in range(COUNT)]
    for k, n in enumerate(NAMES)
}
CLOSES = {
    n: [value + 2 * math.cos(i * (k + 0.7)) for i, value in enumerate(OPENS[n])]
    for k, n in enumerate(NAMES)
}


def _row(entity, field, index, value, known=None, release=1) -> PitRow:
    known = STAMPS[index].decision_time if known is None else known
    return PitRow(entity, field, f"{DAYS[index]}T00:00:00Z", known, value, "1d", release)


def _rows(last=None, halted=()) -> list[PitRow]:
    """The base panel; ``last`` ends names and ``halted`` lists AAA's sessions without a price."""
    rows = []
    for name in NAMES:
        for index in range((last or {}).get(name, COUNT - 1) + 1):
            if name == "AAA" and index in halted:
                continue
            values = {
                "open": OPENS[name][index],
                "close": CLOSES[name][index],
                "volume.provisional": SHARES[name],
                "volume": SHARES[name],
            }
            rows += [_row(name, field, index, value) for field, value in values.items()]
    return rows


def _split(index, ratio, entity="AAA"):
    return [_row(entity, "split.provisional", index, ratio)]


def _dividend(index, amount, entity="AAA"):
    return [
        _row(entity, "dividend.provisional", index, amount),
        _row(entity, "dividend_type.provisional", index, "CD"),
    ]


def _panel(rows=None, policy="provisional_all", **options) -> Panel:
    return Panel(
        stamps=tuple(STAMPS),
        rows=tuple(_rows() if rows is None else rows),
        as_of=STAMPS[-1].decision_time + timedelta(days=200),
        replay_policy=policy,
        sources=(),
        **options,
    )


def _build(panel, session=DAYS[T], horizon=5, **options):
    return build_multi_labels(panel, session, horizon, **RULES, **options)


def _label(panel, entity="AAA", **options):
    return next(label for label in _build(panel, **options).labels if label.entity == entity)


def _excluded(found) -> list[tuple[str, str]]:
    return [(item.entity, item.code) for item in found.exclusions]


def _weights() -> dict[str, float]:
    levels = {n: SHARES[n] * statistics.fmean(CLOSES[n][T - 4 : T + 1]) for n in NAMES}
    return {n: level / sum(levels.values()) for n, level in levels.items()}


def _beta(entity: str, weights: dict[str, float]) -> float:
    days = range(T - 19, T + 1)
    moves = {n: [CLOSES[n][i] / CLOSES[n][i - 1] - 1 for i in days] for n in NAMES}
    basket = [sum(weights[n] * moves[n][j] for n in NAMES) for j in range(len(days))]
    return statistics.linear_regression(basket, moves[entity]).slope


def _code(call, *args, **options) -> str:
    with pytest.raises(PanelRefused) as error:
        call(*args, **options)
    return error.value.code


@pytest.fixture(scope="module")
def synthetic() -> Panel:
    return synthesize(SynthSpec(seed=7))


# -- horizon 1 -----------------------------------------------------------------------------


def _identical(found, base) -> None:
    assert found.session == base.session and found.exclusions == base.exclusions
    assert len(found.labels) == len(base.labels)
    for ours, theirs in zip(found.labels, base.labels, strict=True):
        assert {f.name: getattr(ours, f.name) for f in fields(Label)} == {
            f.name: getattr(theirs, f.name) for f in fields(Label)
        }
        assert ours.to_json() == theirs.to_json() and ours.digest == theirs.digest


@pytest.mark.parametrize("policy", ["provisional_all", "strict_settled"])
@pytest.mark.parametrize("with_finals", [True, False])
def test_horizon_one_is_exactly_the_one_session_label(synthetic, policy, with_finals):
    panel = replace(synthetic, replay_policy=policy)
    finals = planted_final_returns(panel) if with_finals else ()
    events = panel.truth["events"]
    ended = next(panel.index(e["last_session"]) for e in events if e["kind"] == "delisting")
    halt = next(panel.index(e["sessions"][0]) for e in events if e["kind"] == "halt")
    ex_dates = [panel.index(e["session"]) for e in events if e["kind"] in ("split", "dividend")]
    wanted = {ended - 1, ended, halt - 2, *(day - 2 for day in ex_dates), *range(20, 118, 12)}
    rule = BetaRule(window=20, min_observations=10, lookback=100)
    labelled, codes, final_labels = 0, set(), 0
    for index in sorted(wanted):
        session = panel.sessions[index]
        options = {"beta_rule": rule, "final_returns": finals}
        base = build_labels(panel, session, **options)
        _identical(build_multi_labels(panel, session, 1, **options), base)
        # The general path reduces to the same numbers, bit for bit.
        general = multi_module._build(panel, session, 1, None, rule, finals)
        assert [label.to_json() for label in general.labels] == [
            label.to_json() for label in base.labels
        ]
        assert [(e.entity, e.code) for e in general.exclusions] == [
            (e.entity, e.code) for e in base.exclusions
        ]
        labelled += len(base.labels)
        codes |= {item.code for item in base.exclusions}
        final_labels += sum(label.final_return is not None for label in base.labels)
    assert labelled > 50 and "exit_price_missing" in codes
    if policy == "provisional_all":
        assert final_labels == (1 if with_finals else 0)


# -- the window ----------------------------------------------------------------------------


def test_five_sessions_run_from_the_next_open_to_the_open_five_later():
    weights = _weights()
    moves = {n: OPENS[n][T + 6] / OPENS[n][T + 1] - 1 for n in NAMES}
    benchmark = sum(weights[n] * moves[n] for n in NAMES)
    found = _build(_panel())
    assert found.horizon == 5 and not found.exclusions
    assert [label.entity for label in found.labels] == list(NAMES)
    for label in found.labels:
        beta = _beta(label.entity, weights)
        assert (label.entry_session, label.exit_session) == (DAYS[T + 1], DAYS[T + 6])
        assert label.total_return == pytest.approx(moves[label.entity], rel=1e-9)
        assert label.benchmark_return == pytest.approx(benchmark, rel=1e-9)
        assert label.beta == pytest.approx(beta, rel=1e-9)
        assert label.value == pytest.approx(moves[label.entity] - beta * benchmark, rel=1e-9)
        assert label.benchmark_weight_covered == pytest.approx(1)


def test_a_split_and_a_dividend_on_different_days_compound():
    rows = _rows() + _split(T + 3, "1:2") + _dividend(T + 5, 1.5)
    opens = OPENS["AAA"]
    # Two shares from T+3; each is paid 1.5, reinvested at the open of T+5.
    shares = 2 * (1 + 1.5 / opens[T + 5])
    whole = shares * opens[T + 6] / opens[T + 1] - 1
    label = _label(_panel(rows))
    assert label.total_return == pytest.approx(whole, rel=1e-12)
    plain = OPENS["AAA"][T + 6] / opens[T + 1] - 1
    other, base = _label(_panel(rows), "BBB"), _label(_panel(), "BBB")
    assert other.benchmark_return - base.benchmark_return == pytest.approx(
        _weights()["AAA"] * (whole - plain)
    )


@pytest.mark.parametrize(
    ("offset", "counted"), [(0, False), (1, False), (2, True), (6, True), (7, False)]
)
def test_only_ex_dates_after_the_entry_and_up_to_the_exit_count(offset, counted):
    # A dividend on T itself would also move beta, but not the window's return.
    label = _label(_panel(_rows() + _dividend(T + offset, 2.0)))
    opens = OPENS["AAA"]
    factor = 1 + 2.0 / opens[T + offset] if counted else 1
    assert label.total_return == pytest.approx(factor * opens[T + 6] / opens[T + 1] - 1)


def test_a_halt_inside_the_window_compounds_its_splits_and_refuses_its_dividend():
    halted = _rows(halted=(T + 3, T + 4))
    events = _split(T + 3, "1:2") + _split(T + 5, "1:3") + _dividend(T + 5, 1.5)
    label = _label(_panel(halted + events))
    opens = OPENS["AAA"]
    # One share is two after the halt's split. Each of the two is paid 1.5 on T+5 and then becomes
    # three. The dividend is held in cash up to the open of T+5 and reinvested there.
    expected = (opens[T + 5] * 6 + 2 * 1.5) / opens[T + 2] * opens[T + 2] / opens[T + 1]
    expected *= opens[T + 6] / opens[T + 5]
    assert label.total_return == pytest.approx(expected - 1, rel=1e-12)
    # The audit has no row for a session without a price; the next close carries its events.
    own = tuple(DAYS[i] for i in (T, T + 1, T + 2, T + 5, T + 6))
    assert label.audit_sessions == own
    assert [item.to_json() for item in label.benchmark_reads] == [
        {"entities": ["AAA"], "sessions": list(own)},
        {"entities": ["BBB", "CCC"], "sessions": DAYS[T : T + 7]},
    ]
    found = _build(_panel(halted + _dividend(T + 4, 1.5)))
    assert _excluded(found) == [("AAA", "dividend_inside_halt")]


def test_a_dividend_after_a_reverse_split_inside_a_halt_is_paid_on_the_new_shares():
    # 100 old shares become one, so 150 a share is 1.5 an old share: far below the price before
    # the halt, although 150 itself is above it.
    rows = _rows(halted=(T + 3, T + 4)) + _split(T + 3, "100:1") + _dividend(T + 5, 150.0)
    opens = OPENS["AAA"]
    assert opens[T + 2] < 150 < 100 * opens[T + 2]
    expected = (opens[T + 5] / 100 + 150.0 / 100) / opens[T + 1] * opens[T + 6] / opens[T + 5]
    found = _build(_panel(rows))
    assert not found.exclusions
    assert found.labels[0].total_return == pytest.approx(expected - 1, rel=1e-12)
    # Without the split the same dividend is more than the price it is paid from.
    unsplit = _build(_panel(_rows(halted=(T + 3, T + 4)) + _dividend(T + 5, 150.0)))
    assert _excluded(unsplit) == [("AAA", "dividend_exceeds_price")]


def test_splits_on_several_halted_sessions_are_all_carried():
    rows = _rows(halted=(T + 3, T + 4)) + _split(T + 3, "1:2") + _split(T + 4, "1:3")
    opens = OPENS["AAA"]
    label = _label(_panel(rows + _dividend(T + 5, 1.5)))
    expected = 6 * (opens[T + 5] + 1.5) / opens[T + 1] * opens[T + 6] / opens[T + 5]
    assert label.total_return == pytest.approx(expected - 1, rel=1e-12)


def test_a_manifest_correction_inside_the_window_is_applied():
    known = STAMPS[T + 3].decision_time
    symbols = [
        PitRow(n, "lifecycle.symbol", f"{DAYS[0]}T00:00:00Z", STAMPS[0].decision_time, n)
        for n in NAMES
    ]
    cells = {"split": "1:2", "dividend": "", "dividend_type": ""}

    def correction(known):
        return [
            PitRow(
                "historicaldata.net:xs:AAA",
                f"correction.{field}",
                f"{DAYS[T + 3]}T00:00:00Z",
                known,
                value,
            )
            for field, value in cells.items()
        ]

    opens = OPENS["AAA"]
    plain = opens[T + 6] / opens[T + 1]
    label = _label(_panel(_rows() + symbols + correction(known)))
    assert label.total_return == pytest.approx(2 * plain - 1, rel=1e-12)
    late = correction(STAMPS[T + 6].decision_time + TICK)
    assert _label(_panel(_rows() + symbols + late)).total_return == pytest.approx(plain - 1)


def test_beta_is_read_from_the_same_returns_as_the_one_session_labels():
    panel = _panel()
    base = build_labels(panel, DAYS[T], **RULES).labels
    found = _build(panel).labels
    assert len(found) == len(base) == len(NAMES)
    for ours, theirs in zip(found, base, strict=True):
        assert ours.entity == theirs.entity and ours.beta == theirs.beta
        assert ours.beta_reads and ours.beta_reads == theirs.beta_reads


def test_the_benchmark_is_computed_once_and_only_for_a_label(monkeypatch):
    calls = []

    def counted(*args):
        calls.append(args)
        return basket(*args)

    basket = multi_module._basket
    monkeypatch.setattr(multi_module, "_basket", counted)
    assert len(_build(_panel()).labels) == 3 and len(calls) == 1
    # Every member is halted at the exit: all are listed, and there is no benchmark to refuse.
    rows = [row for row in _rows() if row.event_time[:10] != DAYS[T + 6]]
    found = _build(_panel(rows))
    assert _excluded(found) == [(name, "exit_price_missing") for name in NAMES]
    assert not found.labels and len(calls) == 1


def test_a_name_halted_at_the_exit_or_the_entry_is_excluded_and_listed():
    for halted, code in (
        ((T + 6,), "exit_price_missing"),
        ((T + 1,), "entry_price_missing"),
    ):
        found = _build(_panel(_rows(halted=halted)))
        assert _excluded(found) == [("AAA", code)]
        covered = 1 - _weights()["AAA"]
        assert found.labels[0].benchmark_weight_covered == pytest.approx(covered)


@pytest.mark.parametrize("horizon", [0, -5, 2.0, "5", True, None])
def test_a_horizon_is_a_positive_integer(horizon):
    assert _code(_build, _panel(), horizon=horizon) == "parameter_invalid"
    assert _code(stream_index, _panel(), DAYS[T], horizon) == "parameter_invalid"
    assert _code(split_streams, (), _panel(), horizon) == "parameter_invalid"


def test_the_json_says_its_horizon_and_the_data_label_is_carried():
    found = _label(_panel(label="synthetic")).to_json()
    assert found["horizon"] == 5 and found["data_label"] == "synthetic"
    assert found["version"] == multi_module.MULTI_LABEL_VERSION
    one = _label(_panel(), horizon=1).to_json()
    assert "horizon" not in one and one["version"] != found["version"]


# -- maturity ------------------------------------------------------------------------------


def test_the_label_matures_at_the_exit_sessions_decision_time():
    label = _label(_panel())
    assert label.snapshot_at == label.available_at == STAMPS[T + 6].decision_time
    whole = _panel()
    assert _code(_build, whole.truncated(DAYS[T + 5])) == "label_window_open"
    assert _build(whole.truncated(DAYS[T + 6])) == _build(whole)
    assert _code(_build, whole, DAYS[-6]) == "label_window_open"
    assert _build(whole, DAYS[-7]).labels


@pytest.mark.parametrize("index", [T + 1, T + 6])
def test_a_revision_after_the_snapshot_does_not_change_the_label(index):
    snapshot = STAMPS[T + 6].decision_time
    changed = OPENS["AAA"][index] * 1.1
    late = _row("AAA", "open", index, changed, snapshot + TICK, release=2)
    assert _build(_panel([*_rows(), late])) == _build(_panel())
    in_time = _row("AAA", "open", index, changed, snapshot, release=2)
    revised = {T + 1: OPENS["AAA"][T + 1], T + 6: OPENS["AAA"][T + 6], index: changed}
    assert _label(_panel([*_rows(), in_time])).total_return == pytest.approx(
        revised[T + 6] / revised[T + 1] - 1
    )


def test_strict_settled_reads_every_ex_date_ninety_days_after_the_exit(monkeypatch):
    snapshot = STAMPS[T + 6].decision_time
    # Sessions this early have no settled returns to fit beta to, so beta is given.
    beta = multi_module.trailing_betas(
        _panel().view(DAYS[T]),
        multi_module.universe_at(_panel().view(DAYS[T]), RULES["universe_rule"]),
        RULES["beta_rule"],
    )
    assert {e.code for e in _build(_panel(policy="strict_settled")).exclusions} == {
        "beta_history_short"
    }
    monkeypatch.setattr(multi_module, "trailing_betas", lambda *_: beta)

    def rows(split_known):
        return [
            *_rows(),
            _row("AAA", "split", T + 6, "1:2", split_known),
            _row("AAA", "dividend", T + 3, 1.5, STAMPS[T + 3].decision_time + SETTLE),
            _row("AAA", "dividend_type", T + 3, "CD", STAMPS[T + 3].decision_time + SETTLE),
        ]

    opens = OPENS["AAA"]
    paid = (1 + 1.5 / opens[T + 3]) * opens[T + 6] / opens[T + 1]
    label = _label(_panel(rows(snapshot + SETTLE), "strict_settled"))
    assert (label.snapshot_at, label.available_at) == (snapshot, snapshot + SETTLE)
    assert label.total_return == pytest.approx(2 * paid - 1)
    late = _label(_panel(rows(snapshot + SETTLE + TICK), "strict_settled"))
    assert late.total_return == pytest.approx(paid - 1)
    # Prices are still those of the snapshot, not of the later event read.
    price = _row("AAA", "open", T + 6, opens[T + 6] * 1.1, snapshot + TICK, release=2)
    assert _label(_panel([*rows(snapshot + SETTLE), price], "strict_settled")) == label

    kept = [row for row in _rows() if row.event_time[:10] <= DAYS[T + 6]]
    for as_of, refused in ((snapshot + SETTLE - TICK, True), (snapshot + SETTLE, False)):
        cut = replace(_panel(kept, "strict_settled"), as_of=as_of)
        if refused:
            assert _code(_build, cut) == "label_events_unsettled"
        else:
            assert _build(cut).labels


# -- delisting -----------------------------------------------------------------------------


@pytest.mark.parametrize("offset", [1, 3, 5])
def test_a_name_that_ends_in_the_window_runs_to_its_close_and_final_return(offset):
    last = T + offset
    rows = _rows(last={"AAA": last})
    opens, factor = OPENS["AAA"], 1.0
    if offset > 1:
        rows += _split(T + 2, "1:2") + _dividend(last, 1.5)
        factor = (2 if offset > 2 else 1) * (1 + 1.5 / opens[last])
    rows += _split(last + 1, "1:10")  # after its last session: not read
    panel = _panel(rows)

    found = _build(panel)
    assert _excluded(found) == [("AAA", "exit_price_missing")]
    assert [label.entity for label in found.labels] == ["BBB", "CCC"]
    assert found.labels[0].benchmark_weight_covered == pytest.approx(1 - _weights()["AAA"])

    final = FinalReturn("AAA", DAYS[last], -0.3, "plan")
    label = _label(panel, final_returns=[final])
    held = factor * CLOSES["AAA"][last] / opens[T + 1]
    assert label.total_return == pytest.approx(held * 0.7 - 1, rel=1e-12)
    assert (label.final_return, label.final_return_basis) == (-0.3, "plan")
    assert label.audit_sessions == tuple(DAYS[T : last + 1])
    # Every label's benchmark read the ended name up to its last session, and the others in full.
    for each in _build(panel, final_returns=[final]).labels:
        assert [item.to_json() for item in each.benchmark_reads] == [
            {"entities": ["AAA"], "sessions": DAYS[T : last + 1]},
            {"entities": ["BBB", "CCC"], "sessions": DAYS[T : T + 7]},
        ]
    assert label.exit_session == DAYS[T + 6]
    assert label.snapshot_at == STAMPS[T + 6].decision_time
    assert label.benchmark_weight_covered == pytest.approx(1)


def test_a_last_session_with_a_close_but_no_open_still_ends_the_window():
    rows = [
        row
        for row in _rows(last={"AAA": T + 3})
        if (row.entity, row.field, row.event_time[:10]) != ("AAA", "open", DAYS[T + 3])
    ]
    final = FinalReturn("AAA", DAYS[T + 3], -0.3, "plan")
    label = _label(_panel(rows + _dividend(T + 3, 1.5)), final_returns=[final])
    held = (CLOSES["AAA"][T + 3] + 1.5) / OPENS["AAA"][T + 1]
    assert label.total_return == pytest.approx(held * 0.7 - 1)


def test_a_final_return_that_contradicts_the_prices_is_listed():
    ended = _panel(_rows(last={"AAA": T + 3}))
    for panel, named in (
        (_panel(), T + 3),  # it still trades at the exit
        (_panel(), T - 1),
        (ended, T + 2),
        (ended, T + 4),
        (ended, T),
        (_panel(_rows(halted=(T + 5, T + 6))), T + 3),
    ):
        final = FinalReturn("AAA", DAYS[named], -0.3, "plan")
        found = _build(panel, final_returns=[final])
        assert _excluded(found) == [("AAA", "final_return_mismatch")]
    final = FinalReturn("AAA", DAYS[T + 3], -0.3, "plan")
    twice = [final, replace(final, value=-0.5)]
    assert _code(_build, ended, final_returns=twice) == "final_return_repeated"


def test_a_final_return_after_the_window_is_not_its_concern():
    ended = _panel(_rows(last={"AAA": T + 6}))
    final = FinalReturn("AAA", DAYS[T + 6], -0.3, "plan")
    assert _build(ended, final_returns=[final]) == _build(ended)
    assert _label(ended, final_returns=[final]).final_return is None


def test_every_member_of_a_synthetic_universe_is_labelled_or_listed(synthetic):
    last = next(
        synthetic.index(e["last_session"])
        for e in synthetic.truth["events"]
        if e["kind"] == "delisting"
    )
    finals = planted_final_returns(synthetic)
    sessions = synthetic.sessions[last - 6 : last + 1]
    series = build_multi_label_series(synthetic, sessions, final_returns=finals)
    ended = []
    for session, found in series.items():
        accounted = {item.entity for item in (*found.labels, *found.exclusions)}
        universe = multi_module.universe_at(
            synthetic.view(session), multi_module.rule_for(synthetic, None)
        )
        assert accounted == set(universe.names)
        assert all(label.to_json()["data_label"] == "synthetic" for label in found.labels)
        if any(label.final_return is not None for label in found.labels):
            ended.append(session)
    # Its last session is t+1 to t+5 for exactly these five decisions.
    assert ended == list(synthetic.sessions[last - 5 : last])


# -- series and streams --------------------------------------------------------------------


def test_a_series_is_each_sessions_own_labels_in_calendar_order():
    panel = _panel()
    finals = iter([FinalReturn("AAA", DAYS[-1], -0.3, "plan")])
    series = build_multi_label_series(panel, [DAYS[T + 2], DAYS[T]], final_returns=finals, **RULES)
    assert list(series) == [DAYS[T], DAYS[T + 2]]
    assert all(found == _build(panel, session) for session, found in series.items())
    repeated = [DAYS[T], DAYS[T]]
    assert _code(build_multi_label_series, panel, repeated, **RULES) == "session_repeated"
    open_ = [DAYS[T], DAYS[-1]]
    assert _code(build_multi_label_series, panel, open_, **RULES) == "label_window_open"


def test_the_five_streams_partition_the_labels_and_never_overlap():
    panel = _panel()
    sessions = DAYS[15 : COUNT - 6]
    series = build_multi_label_series(panel, sessions, **RULES)
    every = [label for found in series.values() for label in found.labels]
    assert len(every) == len(sessions) * len(NAMES)
    streams = split_streams(series.values(), panel)
    assert streams == split_streams(reversed(every), panel)
    assert list(streams) == [0, 1, 2, 3, 4]

    dealt = [(label.session, label.entity) for found in streams.values() for label in found]
    assert len(dealt) == len(set(dealt)) == len(every)
    assert set(dealt) == {(label.session, label.entity) for label in every}
    for number, found in streams.items():
        assert found and all(DAYS.index(label.session) % 5 == number for label in found)
        assert all(stream_index(panel, label.session) == number for label in found)
        assert list(found) == sorted(found, key=lambda label: (label.session, label.entity))
        for name in NAMES:
            own = [label for label in found if label.entity == name]
            assert len(own) > 1
            for before, after in zip(own, own[1:], strict=False):
                assert DAYS.index(after.session) - DAYS.index(before.session) == 5
                assert before.exit_session == after.entry_session  # they meet at one open


def test_streams_refuse_labels_they_could_not_keep_apart():
    panel = _panel()
    labels = _build(panel).labels
    assert _code(split_streams, labels, panel, 4) == "horizon_mismatch"
    # The same session labels, on a calendar without one of the window's sessions.
    gap = replace(panel, stamps=(*STAMPS[: T + 3], *STAMPS[T + 4 :]))
    assert _code(split_streams, labels, gap) == "horizon_mismatch"
    assert split_streams((), panel, 2) == {0: (), 1: ()}


def test_streams_refuse_a_repeated_label():
    panel = _panel()
    found = _build(panel)
    assert _code(split_streams, [found, found], panel) == "label_repeated"
    assert _code(split_streams, [found, found.labels[0]], panel) == "label_repeated"
    # The same session and entity is a repeat even when the values differ.
    other = replace(found.labels[0], value=0.0)
    assert _code(split_streams, [*found.labels, other], panel) == "label_repeated"


# -- freezing ------------------------------------------------------------------------------


def test_freezing_and_correcting_refuse_a_longer_label():
    panel = _panel()
    label, code = _label(panel), "label_horizon_unsupported"
    one = _label(panel, horizon=1)
    # Before it is available, while it is provisional and once it is past 90 days.
    for as_of in (STAMPS[T].decision_time, label.available_at, panel.as_of):
        assert _code(freeze_label, label, as_of) == code
        assert _code(freeze_labels, [label], as_of) == code
    assert _code(freeze_labels, [one, label], panel.as_of) == code  # raised, not listed
    frozen = FrozenLabel(label, "settled", panel.as_of)
    options = {"universe_rule": RULES["universe_rule"]}
    assert _code(label_correction, frozen, panel, panel.as_of, **options) == code


def test_a_horizon_one_label_freezes_and_corrects_as_the_one_session_label():
    late = STAMPS[T + 2].decision_time + TICK
    revised = _row("AAA", "open", T + 2, OPENS["AAA"][T + 2] * 1.1, late, release=2)
    panel = _panel([*_rows(), revised])
    options = {"universe_rule": RULES["universe_rule"]}
    ours = _build(panel, horizon=1).labels
    theirs = build_labels(panel, DAYS[T], **RULES).labels
    frozen, refused = freeze_labels(ours, panel.as_of)
    assert len(frozen) == len(NAMES) and not refused
    for item, label, base in zip(frozen, ours, theirs, strict=True):
        expected = freeze_label(base, panel.as_of)
        assert item == freeze_label(label, panel.as_of)
        assert item.status == "settled" and item.to_json() == expected.to_json()
        correction = label_correction(item, panel, panel.as_of, **options)
        assert correction is not None
        assert correction == label_correction(expected, panel, panel.as_of, **options)
    early, listed = freeze_labels(ours, STAMPS[T].decision_time)
    assert not early and {item.code for item in listed} == {"label_not_available"}
