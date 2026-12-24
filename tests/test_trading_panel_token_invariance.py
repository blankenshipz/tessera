"""Trading panel: tokens are exact, invariant to later events, and equal in batch and serving."""

from __future__ import annotations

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

from tessera_trading_panel import (  # noqa: E402
    TOKEN_FIELDS,
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    SynthSpec,
    TokenRule,
    UniverseRule,
    build_batch,
    build_single_date,
    canonical_bytes,
    check_future_events,
    check_invariance,
    check_token_fields,
    synthesize,
    token_definition_digest,
    with_future_events,
)

RULES = {
    "universe_rule": UniverseRule(size=5, window=3, min_observations=2, lookback=5),
    "token_rule": TokenRule(volume_window=3, min_volumes=2),
}
START = date(2026, 3, 2)  # a Monday
DAYS = [(START + timedelta(days=i)).isoformat() for i in range(5)]
KNOWN = [datetime.combine(START + timedelta(days=i + 1), time(1), UTC) for i in range(5)]


def _row(entity, field, index, value, known=None, release=1) -> PitRow:
    moment = KNOWN[index] if known is None else known
    return PitRow(entity, field, f"{DAYS[index]}T00:00:00Z", moment, value, "1d", release)


def _hand_panel(*extra: PitRow) -> Panel:
    """AAA splits 1:2 and pays 1.0 on the last session; BBB and CCC are twins; DDD has no volume
    history before the last two sessions."""
    bars = {
        "AAA": ([100, 100, 100, 100, 51], [100, 200, 300, 400, 1200]),
        "BBB": ([50, 50, 50, 50, 50], [100, 100, 100, 100, 100]),
        "CCC": ([50, 50, 50, 50, 50], [100, 100, 100, 100, 100]),
        "DDD": ([None, None, None, 20, 19], [None, None, None, 10, 10]),
    }
    rows = [*extra]
    for name, (closes, volumes) in bars.items():
        for i, (close, volume) in enumerate(zip(closes, volumes, strict=True)):
            if close is None:
                continue
            bar = {"close": close, "high": close * 1.02, "low": close * 0.99}
            rows += [_row(name, field, i, value) for field, value in bar.items()]
            rows.append(_row(name, "volume.provisional", i, volume))
    for field, value in (("split", "1:2"), ("dividend", 1.0), ("dividend_type", "CD")):
        rows.append(_row("AAA", f"{field}.provisional", 4, value))
    stamps = tuple(SessionStamp(day, known) for day, known in zip(DAYS, KNOWN, strict=True))
    return Panel(stamps, tuple(rows), KNOWN[-1] + timedelta(days=100), "provisional_all", ())


def _tokens(panel: Panel, session=DAYS[-1]) -> dict[str, dict]:
    return {row["entity"]: row for row in build_single_date(panel, session, **RULES)}


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7, sessions=80, names=16))


# -- values --------------------------------------------------------------------------------


def test_token_values_on_an_ex_date():
    rows = _tokens(_hand_panel())
    aaa = rows["AAA"]
    assert aaa["total_return"] == pytest.approx((51 * 2 + 1.0) / 100 - 1)
    # Trailing volumes 200, 300, 400 are 400, 600, 800 of today's shares.
    assert aaa["volume_ratio"] == pytest.approx(1200 / 600)
    assert aaa["range"] == pytest.approx(0.03)
    assert rows["BBB"]["total_return"] == 0 and rows["BBB"]["volume_ratio"] == 1
    assert "volume_ratio" not in rows["DDD"] and "rank_volume_ratio" not in rows["DDD"]


def test_ranks_are_cross_sectional_percentiles_with_ties_averaged():
    rows = _tokens(_hand_panel())
    # Returns: DDD -5 %, BBB = CCC = 0, AAA +3 %.
    ranks = {name: row["rank_total_return"] for name, row in rows.items()}
    assert ranks == {"DDD": 0.125, "BBB": 0.5, "CCC": 0.5, "AAA": 0.875}
    # DDD has no ratio, so it takes no place in that ranking.
    ranks = {n: r["rank_volume_ratio"] for n, r in rows.items() if n != "DDD"}
    assert ranks == pytest.approx({"BBB": 1 / 3, "CCC": 1 / 3, "AAA": 5 / 6})


def test_a_bar_that_contradicts_itself_is_refused_not_ranked():
    broken = _row("BBB", "high", 4, 10.0, release=2)
    row = _tokens(_hand_panel(broken))["BBB"]
    assert row["refusals"] == {"range": "price_invalid"}
    assert "range" not in row and "rank_range" not in row and "total_return" in row


# -- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field", ["adj_close", "adj_open", "close", "open", "volume", "adj_volume", "price"]
)
def test_a_price_or_volume_level_is_not_a_token(panel, field):
    session = panel.sessions[40]
    for call in (
        lambda: check_token_fields(["range", field]),
        lambda: build_batch(panel, [session], fields=["range", field]),
        lambda: build_single_date(panel, session, fields=["range", field]),
    ):
        with pytest.raises(PanelRefused) as error:
            call()
        assert error.value.code == "token_not_invariant" and field in error.value.detail


def test_asked_fields_come_back_alone_and_in_one_order(panel):
    assert check_token_fields(reversed(TOKEN_FIELDS)) == TOKEN_FIELDS
    rows = build_single_date(panel, panel.sessions[40], fields=["range"])
    assert rows and all(set(row) & set(TOKEN_FIELDS) == {"range"} for row in rows)


def test_the_definition_digest_follows_the_windows():
    assert token_definition_digest() == token_definition_digest(TokenRule())
    assert token_definition_digest(TokenRule(volume_window=10)) != token_definition_digest()


# -- invariance ----------------------------------------------------------------------------


@pytest.mark.parametrize("policy", ["provisional_all", "provisional_events", "strict_settled"])
def test_later_splits_dividends_and_restatements_change_nothing(policy):
    panel = synthesize(SynthSpec(seed=11, sessions=80, names=16, replay_policy=policy))
    for index in (30, 55, 79):  # the last one has no later session of its own
        report = check_future_events(panel, panel.sessions[index])
        assert report.passed, report.to_json(5)
        assert report.sessions_checked == index + 1 and report.rows_checked > 0


def test_the_future_events_are_adverse_and_are_seen_the_next_session(panel):
    session, following = panel.sessions[50], panel.sessions[51]
    later = with_future_events(panel, session)
    added = set(later.rows) - set(panel.rows)
    assert added and all(row.known > panel.decision_time(session) for row in added)
    assert {row.field for row in added} >= {"split", "dividend", "close", "volume.provisional"}
    assert build_single_date(later, session) == build_single_date(panel, session)
    assert build_single_date(later, following) != build_single_date(panel, following)


def _leaky_builder(panel: Panel, sessions) -> dict[str, list[dict]]:
    """What a pipeline without as-of selection does: the latest release of everything."""
    out = {}
    for session in sessions:
        view = panel.view(session, panel.as_of)
        out[session] = [
            {"entity": name, "close": view.number(name, "close", session)}
            for name in view.rows.entities("close", session)
        ]
    return out


def test_the_check_catches_a_builder_that_reads_later_releases(panel):
    session = panel.sessions[50]
    report = check_future_events(panel, session, builder=_leaky_builder)
    assert not report.passed
    assert {"session": session, "field": "close"}.items() <= report.to_json()["mismatches"][
        -1
    ].items()
    assert report.to_json(1)["mismatch_count"] == len(report.mismatches) > 1


def test_the_check_catches_history_rewritten_in_place(panel):
    """A redelivered panel whose past value changed under its original ``known_at``."""
    session = panel.sessions[50]
    member = build_single_date(panel, session)[0]["entity"]
    key = (member, "close", f"{session}T00:00:00Z", "1d")
    target = next(row for row in panel.rows if row.key == key)
    changed = PitRow.of({**target.to_json(), "value": target.value * 1.001})
    rows = tuple(changed if row == target else row for row in panel.rows)
    later = replace(panel, rows=rows)
    assert check_invariance(panel, later, panel.sessions[49]).passed
    assert not check_invariance(panel, later, session).passed


def test_different_calendars_are_not_compared(panel):
    stamps = (*panel.stamps[:10], *panel.stamps[11:])
    other = replace(panel, stamps=stamps)
    assert check_invariance(panel, other, panel.sessions[9]).passed
    with pytest.raises(PanelRefused) as error:
        check_invariance(panel, other, panel.sessions[20])
    assert error.value.code == "calendar_mismatch"


# -- batch and single date -----------------------------------------------------------------


@pytest.mark.parametrize("policy", ["provisional_all", "provisional_events", "strict_settled"])
def test_batch_and_single_date_agree_exactly_on_every_session(policy):
    panel = synthesize(SynthSpec(seed=5, sessions=80, names=16, replay_policy=policy))
    batch = build_batch(panel)
    assert tuple(batch) == panel.sessions and batch[panel.sessions[-1]]
    for session in panel.sessions:
        alone = build_single_date(panel, session)
        assert canonical_bytes(alone) == canonical_bytes(batch[session]), session


def test_a_batch_does_not_depend_on_which_other_sessions_it_holds(panel):
    asked = [panel.sessions[i] for i in (60, 20, 41)]
    batch = build_batch(panel, asked)
    assert list(batch) == sorted(asked)
    for session in asked:
        assert batch[session] == build_single_date(panel, session)
        assert batch[session] == build_single_date(panel.truncated(session), session)
    with pytest.raises(PanelRefused) as error:
        build_batch(panel, [asked[0], asked[0]])
    assert error.value.code == "session_repeated"
