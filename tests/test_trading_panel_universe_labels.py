"""Trading panel: universe membership, returns, beta-residual labels and the freeze rule.

The label tests use a small hand-built panel and recompute the expected numbers here from its
raw prices, without the package's own arithmetic.
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in ("tessera-trading-panel", "tessera-trading-historicaldata"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_historicaldata import integrity  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    BetaRule,
    FinalReturn,
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    SynthSpec,
    UniverseRule,
    audit_to_json,
    build_labels,
    build_universes,
    freeze_label,
    freeze_labels,
    label_correction,
    label_status,
    planted_final_returns,
    session_return,
    synthesize,
    total_return,
    universe_at,
)
from tessera_trading_panel import labels as labels_module  # noqa: E402

NAMES = ("AAA", "BBB", "CCC")
SHARES = {"AAA": 3000, "BBB": 2000, "CCC": 1000}
COUNT = 30
T = 25  # the decision session; the window is open(26) -> open(27)
RULES = {
    "universe_rule": UniverseRule(size=3, window=5, min_observations=3, lookback=10),
    "beta_rule": BetaRule(window=20, min_observations=10, lookback=25),
}
TICK = timedelta(microseconds=1)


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


def _row(entity, field, index, value, known, release=1) -> PitRow:
    return PitRow(entity, field, f"{DAYS[index]}T00:00:00Z", known, value, "1d", release)


def _rows(opens=OPENS, closes=CLOSES, last=None) -> list[PitRow]:
    rows = []
    for name in NAMES:
        for index in range(COUNT if (last or {}).get(name) is None else last[name] + 1):
            values = {
                "open": opens[name][index],
                "close": closes[name][index],
                "volume.provisional": SHARES[name],
                "volume": SHARES[name],
            }
            known = STAMPS[index].decision_time
            rows += [_row(name, field, index, value, known) for field, value in values.items()]
    return rows


def _panel(rows=None, policy="provisional_all") -> Panel:
    return Panel(
        stamps=tuple(STAMPS),
        rows=tuple(_rows() if rows is None else rows),
        as_of=STAMPS[-1].decision_time + timedelta(days=200),
        replay_policy=policy,
        sources=(),
    )


def _label(panel, entity="AAA", session=DAYS[T], **options):
    found = build_labels(panel, session, **RULES, **options)
    return next(label for label in found.labels if label.entity == entity)


def _weights() -> dict[str, float]:
    """Mean close times shares over the latest five sessions, normalised."""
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


@pytest.fixture(scope="module")
def universes(synthetic):
    return build_universes(synthetic)


def _event(panel: Panel, kind: str) -> dict:
    return next(e for e in panel.truth["events"] if e["kind"] == kind)


# -- universe ------------------------------------------------------------------------------


def test_weights_are_the_trailing_dollar_volume_shares():
    universe = universe_at(_panel().view(DAYS[T]), RULES["universe_rule"])
    expected = _weights()
    assert universe.names == tuple(sorted(NAMES, key=expected.get, reverse=True))
    assert universe.weights == pytest.approx(expected, rel=1e-12)
    top = universe_at(_panel().view(DAYS[T]), replace(RULES["universe_rule"], size=2))
    assert top.names == universe.names[:2] and sum(top.weights.values()) == pytest.approx(1)


def test_past_universes_are_fixed_by_data_through_each_session(synthetic, universes):
    for session in synthetic.sessions[10::15]:
        through = synthetic.sessions[: synthetic.index(session) + 1]
        rebuilt = build_universes(synthetic.truncated(session))
        assert rebuilt == {day: universes[day] for day in through}


def test_a_delisted_name_stays_in_every_universe_it_traded_in(synthetic, universes):
    event = _event(synthetic, "delisting")
    last = synthetic.index(event["last_session"])
    for index, session in enumerate(synthetic.sessions[10:], start=10):
        assert (event["entity"] in universes[session].names) == (index <= last), session


def test_names_enter_and_leave_and_a_halt_is_only_a_gap(synthetic, universes):
    def member(kind, index):
        return _event(synthetic, kind)["entity"] in universes[synthetic.sessions[index]].names

    assert not member("enters_universe", 40) and member("enters_universe", -1)
    assert member("leaves_universe", 40) and not member("leaves_universe", -1)
    listed = synthetic.index(_event(synthetic, "listing")["first_session"])
    assert not member("listing", listed) and member("listing", listed + 10)
    halted = _event(synthetic, "halt")["sessions"]
    first, last = synthetic.index(halted[0]), synthetic.index(halted[-1])
    assert [member("halt", i) for i in range(first - 1, last + 2)] == [
        True,
        *[False] * len(halted),
        True,
    ]


# -- returns -------------------------------------------------------------------------------


def test_the_return_includes_the_split_and_dividend_of_its_own_ex_date():
    known = STAMPS[T].decision_time
    events = {"split": "1:2", "dividend": 1.5, "dividend_type": "CD"}
    provisional = [_row("AAA", f"{f}.provisional", T, v, known) for f, v in events.items()]
    settled = [_row("AAA", f, T, v, known + timedelta(days=90)) for f, v in events.items()]
    rows = _rows() + provisional + settled
    before, after = CLOSES["AAA"][T - 1], CLOSES["AAA"][T]
    whole, raw = (after * 2 + 1.5) / before - 1, after / before - 1

    for policy in ("provisional_all", "provisional_events"):
        found = session_return(_panel(rows, policy).view(DAYS[T]), "AAA")
        assert found.value == pytest.approx(whole, rel=1e-12) and found.events_settled
        # The day before the ex-date knows nothing of it.
        earlier = session_return(_panel(rows, policy).view(DAYS[T - 1]), "AAA").value
        assert earlier == pytest.approx(before / CLOSES["AAA"][T - 2] - 1)

    strict = _panel(rows, "strict_settled")
    found = session_return(strict.view(DAYS[T]), "AAA")
    assert found.value == pytest.approx(raw) and not found.events_settled
    found = session_return(strict.view(DAYS[T], known + timedelta(days=90)), "AAA")
    assert found.value == pytest.approx(whole) and found.events_settled


def test_a_return_across_a_halt_says_so_and_refuses_a_dividend_inside_it():
    halted = [
        row
        for row in _rows()
        if not (row.entity == "AAA" and row.event_time[:10] in DAYS[T - 2 : T])
    ]
    split = _row("AAA", "split.provisional", T - 1, "1:2", STAMPS[T].decision_time)
    found = session_return(_panel([*halted, split]).view(DAYS[T]), "AAA")
    assert found.previous_session == DAYS[T - 3] and not found.adjacent
    assert found.value == pytest.approx(2 * CLOSES["AAA"][T] / CLOSES["AAA"][T - 3] - 1)
    cash = _row("AAA", "dividend.provisional", T - 1, 1.0, STAMPS[T].decision_time)
    view = _panel([*halted, cash]).view(DAYS[T])
    assert _code(session_return, view, "AAA") == "dividend_inside_halt"


def test_adjusted_prices_and_a_missing_vendor_package_are_refused(monkeypatch):
    view = _panel().view(DAYS[T])
    assert _code(session_return, view, "AAA", price_field="adj_close") == "adjusted_price_refused"
    monkeypatch.setitem(sys.modules, "tessera_trading_historicaldata", None)
    assert _code(total_return, 1.0, 2.0) == "returns_package_absent"
    assert _code(build_labels, _panel(), DAYS[T], **RULES) == "returns_package_absent"


# -- labels --------------------------------------------------------------------------------


def test_the_label_is_the_beta_residual_from_the_next_open():
    weights = _weights()
    moves = {n: OPENS[n][T + 2] / OPENS[n][T + 1] - 1 for n in NAMES}
    benchmark = sum(weights[n] * moves[n] for n in NAMES)
    found = build_labels(_panel(), DAYS[T], **RULES)
    assert [label.entity for label in found.labels] == list(NAMES) and not found.exclusions
    for label in found.labels:
        beta = _beta(label.entity, weights)
        assert (label.entry_session, label.exit_session) == (DAYS[T + 1], DAYS[T + 2])
        assert label.total_return == pytest.approx(moves[label.entity], rel=1e-9)
        assert label.benchmark_return == pytest.approx(benchmark, rel=1e-9)
        assert label.beta == pytest.approx(beta, rel=1e-9)
        assert label.value == pytest.approx(moves[label.entity] - beta * benchmark, rel=1e-9)
        assert label.benchmark_weight_covered == pytest.approx(1)


def test_the_label_includes_its_exit_ex_date_and_ignores_the_entry_one():
    event = {"split": "1:2", "dividend": 1.0, "dividend_type": "CD"}

    def rows(index):
        known = STAMPS[index].decision_time
        return _rows() + [
            _row("AAA", f"{f}.provisional", index, v, known) for f, v in event.items()
        ]

    bought, sold = OPENS["AAA"][T + 1], OPENS["AAA"][T + 2]
    inside = _label(_panel(rows(T + 2)))
    assert inside.total_return == pytest.approx((sold * 2 + 1.0) / bought - 1)
    # A buyer at the entry session's open bought after that session's ex-date.
    assert _label(_panel(rows(T + 1))).total_return == pytest.approx(sold / bought - 1)


def test_the_truth_snapshot_is_the_close_of_the_first_day_after_the_window():
    label = _label(_panel())
    snapshot = STAMPS[T + 2].decision_time
    assert label.snapshot_at == label.available_at == snapshot
    changed = OPENS["AAA"][T + 2] * 1.1

    in_time = _row("AAA", "open", T + 2, changed, snapshot, release=2)
    assert _label(_panel([*_rows(), in_time])).total_return == pytest.approx(
        changed / OPENS["AAA"][T + 1] - 1
    )
    late = _row("AAA", "open", T + 2, changed, snapshot + TICK, release=2)
    assert _label(_panel([*_rows(), late])) == label


def test_a_later_vendor_correction_is_reported_beside_the_frozen_label():
    corrected_at = STAMPS[T + 2].decision_time + timedelta(days=30)
    changed = OPENS["AAA"][T + 2] * 1.1
    late = _row("AAA", "open", T + 2, changed, corrected_at, release=2)
    panel = _panel([*_rows(), late])
    label = _label(panel)
    frozen = freeze_label(label, panel.as_of)
    sealed = frozen.digest
    rule = {"universe_rule": RULES["universe_rule"]}
    assert label_correction(frozen, panel, corrected_at - TICK, **rule) is None
    report = label_correction(frozen, panel, corrected_at, **rule)
    benchmark = label.benchmark_return + _weights()["AAA"] * (
        (changed - OPENS["AAA"][T + 2]) / OPENS["AAA"][T + 1]
    )
    revised = changed / OPENS["AAA"][T + 1] - 1
    assert report.revised_total_return == pytest.approx(revised)
    assert report.revised_benchmark_return == pytest.approx(benchmark)
    assert report.revised_value == pytest.approx(revised - label.beta * benchmark)
    assert report.frozen_value == label.value and report.frozen_sha256 == sealed
    assert frozen.digest == sealed and frozen.label == label


def test_strict_settled_waits_for_the_ex_date_to_settle():
    known = STAMPS[T + 2].decision_time
    split = _row("AAA", "split", T + 2, "1:2", known + timedelta(days=90))
    panel = _panel([*_rows(), split], "strict_settled")
    # Trailing returns without settled events are no beta observations.
    found = build_labels(panel, DAYS[T], **RULES)
    assert not found.labels and {e.code for e in found.exclusions} == {"beta_history_short"}
    cut = replace(panel, rows=panel.rows[:0], as_of=known + timedelta(days=89))
    assert _code(build_labels, cut, DAYS[T], **RULES) == "label_events_unsettled"


def test_an_open_window_has_no_label():
    assert _code(build_labels, _panel(), DAYS[-2], **RULES) == "label_window_open"
    assert build_labels(_panel(), DAYS[-3], **RULES).labels


def test_a_delisted_name_needs_the_final_return_and_is_never_dropped_silently():
    panel = _panel(_rows(last={"AAA": T + 1}))
    found = build_labels(panel, DAYS[T], **RULES)
    assert [(e.entity, e.code) for e in found.exclusions] == [("AAA", "exit_price_missing")]
    assert found.labels[0].benchmark_weight_covered == pytest.approx(1 - _weights()["AAA"])

    final = FinalReturn("AAA", DAYS[T + 1], -0.3, "plan")
    label = _label(panel, final_returns=[final])
    held = CLOSES["AAA"][T + 1] / OPENS["AAA"][T + 1]
    assert label.total_return == pytest.approx(held * 0.7 - 1)
    assert (label.final_return, label.final_return_basis) == (-0.3, "plan")
    assert label.audit_sessions == (DAYS[T], DAYS[T + 1])
    # A final return for a name that still trades is a contradiction, not a label.
    found = build_labels(_panel(), DAYS[T], **RULES, final_returns=[final])
    assert [(e.entity, e.code) for e in found.exclusions] == [("AAA", "final_return_mismatch")]


def test_every_member_of_a_synthetic_universe_is_labelled_or_listed(synthetic, universes):
    last = synthetic.index(_event(synthetic, "delisting")["last_session"])
    finals = planted_final_returns(synthetic)
    for index in (last - 1, last, synthetic.index(_event(synthetic, "halt")["sessions"][0]) - 2):
        session = synthetic.sessions[index]
        found = build_labels(synthetic, session, final_returns=finals)
        accounted = [item.entity for item in (*found.labels, *found.exclusions)]
        assert sorted(accounted) == sorted(universes[session].names)
        assert all(label.to_json()["data_label"] == "synthetic" for label in found.labels)
        ended = [label.entity for label in found.labels if label.final_return is not None]
        assert ended == ([finals[0].entity] if index == last - 1 else [])


# -- freeze --------------------------------------------------------------------------------


def test_settled_begins_exactly_ninety_days_after_the_session():
    assert labels_module.LABEL_SETTLE == integrity.LABEL_SETTLE == timedelta(days=90)
    boundary = datetime.fromisoformat(DAYS[T]).replace(tzinfo=UTC) + timedelta(days=90)
    for moment, status in (
        (boundary - TICK, "provisional"),
        (boundary, "settled"),
        (boundary.date().isoformat(), "settled"),
        ((boundary - timedelta(days=1)).date().isoformat(), "provisional"),
    ):
        assert label_status(DAYS[T], moment) == status
        assert integrity.label_status(DAYS[T], moment) == status
    label = _label(_panel())
    assert freeze_label(label, boundary).status == "settled"  # no audit needed once settled
    assert _code(freeze_label, label, boundary - TICK) == "label_provisional_not_clean"


def _audited(*, halved_from=None, adjusted=True, through=T + 2, last=None, finals=()):
    """The labels, and the vendor audit as downloaded at the close of session ``through``
    (default: the labels' own snapshot)."""
    closes = {n: list(v) for n, v in CLOSES.items()}
    opens = {n: list(v) for n, v in OPENS.items()}
    if halved_from is not None:
        for series in (opens["AAA"], closes["AAA"]):
            series[halved_from:] = [value / 2 for value in series[halved_from:]]
    moment = STAMPS[through].decision_time
    rows = _rows(opens, closes, last)
    if adjusted:
        rows += [
            _row(n, "adj_close", i, closes[n][i], moment)
            for n in NAMES
            for i in range(through + 1)
            if i <= (last or {}).get(n, through)
        ]
    panel = _panel(rows)
    seen = panel.view(DAYS[through]).rows.values()
    report = integrity.audit_corporate_actions(integrity.price_days(seen))
    return build_labels(panel, DAYS[T], **RULES, final_returns=finals).labels, report, moment


def test_a_provisional_label_is_frozen_only_when_its_audit_is_clean():
    labels, report, snapshot = _audited()
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert [item.status for item in frozen] == ["provisional"] * 3 and not refused
    assert _code(freeze_label, labels[0], snapshot - TICK, report) == "label_not_available"
    # The report survives JSON; its bare JSON cannot say what was checked and is refused.
    stored = json.loads(json.dumps(audit_to_json(report)))
    assert freeze_labels(labels, snapshot, stored) == (frozen, ())
    assert _code(freeze_labels, labels, snapshot, report.to_json()) == "audit_clean_set_absent"


@pytest.mark.parametrize("day", [T, T + 1, T + 2])
def test_a_split_the_vendor_has_not_entered_blocks_every_label_it_is_benchmarked_in(day):
    labels, report, snapshot = _audited(halved_from=day)
    assert [(f.lifecycle, f.day, f.code) for f in report.findings] == [
        ("AAA", DAYS[day], "ca_unadjusted_drop")
    ]
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert not frozen
    assert [(e.entity, e.code) for e in refused] == [
        ("AAA", "label_provisional_not_clean"),
        ("BBB", "audit_benchmark_not_clean"),
        ("CCC", "audit_benchmark_not_clean"),
    ]
    assert f"AAA {DAYS[day]}" in refused[1].detail


def test_the_unentered_split_really_is_in_the_other_names_benchmark():
    clean, bad = (_audited(halved_from=day)[0] for day in (None, T + 2))
    moved = [b.benchmark_return - c.benchmark_return for b, c in zip(bad, clean, strict=True)]
    assert max(moved) < -0.2
    assert [b.total_return == c.total_return for b, c in zip(bad, clean, strict=True)] == [
        False,
        True,
        True,
    ]


@pytest.mark.parametrize("day", [T - 19, T - 1])
def test_an_unentered_split_on_a_beta_day_blocks_the_name_and_the_names_fitted_to_it(day):
    # RULES fit beta to twenty returns, T-19 to T; the basket holds AAA on each of them.
    labels, report, snapshot = _audited(halved_from=day)
    assert [(f.lifecycle, f.day) for f in report.findings] == [("AAA", DAYS[day])]
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert not frozen
    assert [(e.entity, e.code) for e in refused] == [(n, "audit_beta_not_clean") for n in NAMES]


def test_a_finding_outside_the_label_and_beta_windows_does_not_block():
    labels, report, moment = _audited(halved_from=T - 20)
    assert [(f.lifecycle, f.day) for f in report.findings] == [("AAA", DAYS[T - 20])]
    frozen, refused = freeze_labels(labels, moment, report)
    assert [item.label.entity for item in frozen] == list(NAMES) and not refused
    assert {item.status for item in frozen} == {"provisional"}


def test_an_audit_of_rows_known_after_the_snapshot_is_refused():
    labels, report, moment = _audited(through=T + 4)
    assert not report.findings and report.known_through > labels[0].to_json()["snapshot_at"]
    stored = json.loads(json.dumps(audit_to_json(report)))
    for audit in (report, stored):
        frozen, refused = freeze_labels(labels, moment, audit)
        assert not frozen and [e.code for e in refused] == ["audit_after_snapshot"] * 3
    # The snapshot's own audit still serves a later freeze, and a settled label needs none.
    _, own, _ = _audited()
    assert len(freeze_labels(labels, moment, own)[0]) == 3
    settled, refused = freeze_labels(labels, moment + timedelta(days=90), report)
    assert {item.status for item in settled} == {"settled"} and not refused


def test_an_audit_that_does_not_say_what_it_read_is_refused():
    labels, report, snapshot = _audited()
    assert _code(freeze_labels, labels, snapshot, replace(report, known_through=None)) == (
        "audit_time_absent"
    )


def test_a_label_records_exactly_the_returns_it_was_computed_from():
    window, beta_days = DAYS[T : T + 3], DAYS[T - 19 : T + 1]
    for label in _audited()[0]:
        found = label.to_json()
        assert found["benchmark_reads"] == [{"entities": list(NAMES), "sessions": window}]
        assert found["beta_reads"] == [{"entities": list(NAMES), "sessions": beta_days}]
    # A label that lost its record cannot be checked, so it is not frozen as if it were clean.
    labels, report, snapshot = _audited()
    for name, code in (
        ("benchmark_reads", "audit_benchmark_not_clean"),
        ("beta_reads", "audit_beta_not_clean"),
    ):
        bare = replace(labels[0], **{name: ()})
        assert name not in bare.to_json()
        assert _code(freeze_label, bare, snapshot, report) == code


def test_only_members_that_are_in_the_benchmark_are_audited_for_it():
    # AAA ends on the entry session with an unentered split there. Without a final return it is
    # in no benchmark; with one it is, and is read on the two sessions it traded.
    ended = {"halved_from": T + 1, "last": {"AAA": T + 1}}
    labels, report, snapshot = _audited(**ended)
    assert report.findings
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert [item.label.entity for item in frozen] == ["BBB", "CCC"] and not refused

    final = FinalReturn("AAA", DAYS[T + 1], -0.3, "plan")
    labels, report, snapshot = _audited(**ended, finals=[final])
    assert [item.to_json() for item in labels[1].benchmark_reads] == [
        {"entities": ["AAA"], "sessions": DAYS[T : T + 2]},
        {"entities": ["BBB", "CCC"], "sessions": DAYS[T : T + 3]},
    ]
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert not frozen and [e.code for e in refused][1:] == ["audit_benchmark_not_clean"] * 2
    # Its missing exit session is no reason to refuse.
    labels, report, snapshot = _audited(last={"AAA": T + 1}, finals=[final])
    assert len(freeze_labels(labels, snapshot, report)[0]) == 3


def test_a_day_that_was_not_checked_is_not_clean():
    labels, report, snapshot = _audited(adjusted=False)
    assert not report.findings and not report.clean
    frozen, refused = freeze_labels(labels, snapshot, report)
    assert not frozen and len(refused) == 3
