"""Each pre-trade limit, the order of reasons, and the kill switch."""

from decimal import Decimal as D

import pytest
from trading_execution_builders import at, bar, broker, codes, order, profile

# isort: split
from tessera_trading_execution import (
    RISK_CODES,
    ExecutionRefused,
    KillSwitch,
    OrderStatus,
    RiskContext,
    RiskLimits,
    evaluate_order,
)

LATER = at(0, "16:30:00")
NAMES = [profile(s, locatable=True, borrow_shares=10**6) for s in ("SYNA", "SYNB")]


def context(**changes) -> RiskContext:
    fields = {
        "equity": D(1_000_000),
        "session_equity": D(1_000_000),
        "marks": {"SYNA": D(100), "SYNB": D(100)},
        "adv_usd": {"SYNA": D(10**8), "SYNB": D(10**8)},
        "kill_switch": KillSwitch(D(1_000_000)),
    }
    return RiskContext(**{**fields, **changes})


def check(intent, limits, **changes):
    return evaluate_order(intent, intent.quantity, context(**changes), RiskLimits(**limits))


@pytest.mark.parametrize(
    ("limit", "value", "code"),
    [
        ("max_order_notional", 100_000, "max_order_notional_exceeded"),
        ("max_order_participation", "0.001", "max_order_participation_exceeded"),
        ("max_position_weight", "0.1", "max_position_weight_exceeded"),
        ("max_gross", "0.1", "max_gross_exceeded"),
        ("max_net", "0.1", "max_net_exceeded"),
        ("max_daily_turnover", "0.05", "max_daily_turnover_exceeded"),
    ],
)
@pytest.mark.parametrize("side", ["buy", "sell_short"])
def test_a_limit_allows_its_own_value_and_refuses_one_share_more(limit, value, code, side):
    limits = {limit: value}
    assert check(order(side=side, quantity=1_000), limits).allowed
    decision = check(order(side=side, quantity=1_001), limits)
    [reason] = decision.rejections
    assert (reason.code, reason.limit, reason.allowed) == (code, limit, D(str(value)))
    assert reason.observed > reason.allowed
    assert reason.requires_escalation and decision.requires_escalation
    assert limit in reason.message


@pytest.mark.parametrize(
    ("limit", "quantity", "equity", "held"),
    [
        ("0.333333", 10_000, 3_000_000, 0),  # over by a third of 0.000001
        ("0.1", 1, 10**15, 10**12),  # over by one share in 10**12
    ],
)
def test_the_smallest_breach_still_shows_as_one(limit, quantity, equity, held):
    decision = check(
        order(quantity=quantity),
        {"max_gross": limit},
        equity=D(equity),
        positions={"SYNA": held},
    )
    [reason] = decision.rejections
    assert reason.observed == D(limit) + D("0.000001")
    assert f"would be {reason.observed}, over the max_gross limit of {limit}" in reason.message


def test_no_limit_has_a_default():
    assert check(order(quantity=10**6), {}).allowed


def test_reasons_come_in_one_fixed_order():
    limits = dict.fromkeys(
        (
            "max_daily_turnover",
            "max_net",
            "max_gross",
            "max_position_weight",
            "max_order_participation",
            "max_order_notional",
        ),
        0,
    )
    tripped = KillSwitch(D(1)).trip("synthetic", at(0))
    decision = check(order(), limits, kill_switch=tripped)
    expected = [code for code in RISK_CODES if code != "equity_not_positive"]
    assert [r.code for r in decision.rejections] == expected
    assert decision == check(order(), limits, kill_switch=tripped)


def test_gross_adds_and_net_offsets_longs_and_shorts():
    held = {"SYNB": -5_000}  # -50% of equity
    buy = order(quantity=5_000)
    assert check(buy, {"max_net": 0}, positions=held).allowed
    assert check(buy, {"max_gross": 1}, positions=held).allowed
    assert not check(buy, {"max_gross": "0.99"}, positions=held).allowed
    more = order(side="sell_short", quantity=1)
    assert not check(more, {"max_net": "0.5"}, positions=held).allowed


def test_open_orders_count_as_filled():
    paper = broker(*NAMES, limits={"max_gross": "0.5"})
    assert paper.submit(order("a", quantity=3_000)).status is OrderStatus.ACCEPTED
    assert codes(paper.submit(order("b", symbol="SYNB", quantity=3_000))) == ["max_gross_exceeded"]
    paper.cancel("a", at(0, "14:01:00"))
    retry = order("c", symbol="SYNB", quantity=3_000, submitted_at=at(0, "14:02:00"))
    assert paper.submit(retry).status is OrderStatus.ACCEPTED


def test_opposite_open_orders_do_not_offset_net():
    paper = broker(*NAMES, limits={"max_net": "0.1"})
    paper.submit(order("short", "sell_short", 1_000, symbol="SYNB"))
    assert codes(paper.submit(order("buy", quantity=1_001))) == ["max_net_exceeded"]


def test_a_limit_price_above_the_mark_is_what_is_checked():
    assert not check(
        order(quantity=1_000, limit_price=101), {"max_order_notional": 100_000}
    ).allowed
    # A low limit does not make a buy look small: the mark is used.
    assert not check(order(quantity=1_001, limit_price=1), {"max_order_notional": 100_000}).allowed


def test_closing_ignores_exposure_limits_but_not_order_size():
    sell = order(side="sell", quantity=5_000)
    held = {"SYNA": 20_000}
    tight = {"max_gross": 0, "max_net": 0, "max_position_weight": 0}
    assert check(sell, tight, positions=held).allowed
    decision = check(sell, {**tight, "max_order_notional": 1}, positions=held)
    assert [r.code for r in decision.rejections] == ["max_order_notional_exceeded"]


@pytest.mark.parametrize(("convention", "cap"), [("half_sum", "0.1"), ("sum_abs", "0.2")])
def test_turnover_counts_the_session_and_follows_the_convention(convention, cap):
    paper = broker(limits={"max_daily_turnover": cap, "turnover_convention": convention})
    paper.submit(order("a", quantity=1_500))
    paper.on_bars([bar()])
    assert codes(paper.submit(order("b", quantity=501, submitted_at=LATER))) == [
        "max_daily_turnover_exceeded"
    ]
    assert paper.submit(order("c", quantity=500, submitted_at=LATER)).status is OrderStatus.ACCEPTED
    # A new session starts from nothing.
    tomorrow = order("d", quantity=2_000, submitted_at=at(1))
    assert paper.submit(tomorrow).status is OrderStatus.ACCEPTED


@pytest.mark.parametrize("changes", [{"equity": D(0)}, {"equity": D(-1)}, {"session_equity": D(0)}])
def test_nothing_opens_without_equity_but_closing_still_works(changes):
    limits = {"max_daily_turnover": 1}
    assert [r.code for r in check(order(), limits, **changes).rejections] == ["equity_not_positive"]
    assert check(order(side="sell"), limits, positions={"SYNA": 100}, **changes).allowed


@pytest.mark.parametrize(
    "limits",
    [
        {"max_gross": -1},
        {"max_drawdown": "1.1"},
        {"max_net": "nan"},
        {"turnover_convention": "daily"},
    ],
)
def test_bad_limits_are_refused(limits):
    with pytest.raises(ExecutionRefused, match="input_invalid"):
        RiskLimits(**limits)


# -- kill switch ---------------------------------------------------------------------------


def test_the_switch_trips_past_the_limit_and_stays_tripped():
    limits = RiskLimits(max_drawdown="0.1")
    switch = KillSwitch(D(100)).observe(D(200), limits, at(0))
    assert switch.peak_equity == 200
    assert not switch.observe(D(180), limits, at(0)).tripped  # exactly 10%
    tripped = switch.observe(D("179.99"), limits, at(0))
    assert (tripped.tripped, tripped.reason) == (True, "max_drawdown")
    assert tripped.observe(D(500), limits, at(1)).tripped


def stopped():
    """Long 5,000 at 100 when the price falls to 70: equity 850,000, a 15% drawdown."""
    paper = broker(*NAMES, limits={"max_drawdown": "0.1", "max_daily_turnover": "0.3"})
    paper.submit(order("hold", quantity=5_000))
    paper.submit(order("resting", limit_price=10, time_in_force="gtc"))
    paper.on_bars([bar(close=70)])
    return paper


def test_a_drawdown_cancels_open_risk_blocks_more_and_lets_the_book_out():
    paper = stopped()
    assert paper.equity == 850_000
    [event] = paper.kill_switch_events
    assert (event.action, event.detail) == ("tripped", "max_drawdown")
    resting = paper.manager.by_key("resting")
    assert (resting.status, codes(resting)) == (OrderStatus.CANCELED, ["kill_switch_tripped"])
    for key, side in (("buy", "buy"), ("short", "sell_short")):
        blocked = paper.submit(order(key, side, 1, LATER, "SYNB"))
        assert codes(blocked) == ["kill_switch_tripped"]
        assert blocked.reasons[0].requires_escalation
    # Selling everything breaks the turnover cap, which must not trap a stopped book.
    assert paper.submit(order("out", "sell", 5_000, LATER)).status is OrderStatus.ACCEPTED
    paper.on_bars([bar(slot=1, price=70)])
    assert paper.ledger.positions == {}
    assert paper.verify().passed


def test_a_reset_needs_an_approval_and_starts_a_new_peak():
    paper = stopped()
    with pytest.raises(ExecutionRefused, match="input_invalid"):
        paper.reset_kill_switch("", LATER)
    assert paper.kill_switch.tripped
    paper.reset_kill_switch("synthetic-approval", LATER)
    assert paper.kill_switch == KillSwitch(D(850_000))
    assert paper.kill_switch_events[-1].detail == "synthetic-approval"
    assert (
        paper.submit(order("again", quantity=1, submitted_at=LATER)).status is OrderStatus.ACCEPTED
    )


def test_a_trip_by_hand_keeps_closing_orders():
    paper = broker()
    paper.submit(order("a"))
    paper.on_bars([bar()])
    paper.submit(order("sell", "sell", 50, LATER))
    paper.submit(order("buy", "buy", 50, LATER))
    paper.trip_kill_switch("synthetic stop", LATER)
    paper.trip_kill_switch("again", LATER)
    assert [e.detail for e in paper.kill_switch_events] == ["synthetic stop"]
    assert paper.manager.by_key("sell").status is OrderStatus.ACCEPTED
    assert paper.manager.by_key("buy").status is OrderStatus.CANCELED


def test_a_trip_while_a_bar_runs_cannot_undo_the_fill_at_its_open():
    paper = broker(*NAMES, max_participation="0.01")
    paper.submit(order("small", quantity=5_000))
    paper.submit(order("large", quantity=25_000, symbol="SYNB", time_in_force="gtc"))
    running = at(0, "15:00:00")
    paper.trip_kill_switch("synthetic stop", running)
    # New risk is refused at once, and a reset does not bring the canceled orders back.
    assert codes(paper.submit(order("new", quantity=1, submitted_at=running))) == [
        "kill_switch_tripped"
    ]
    paper.reset_kill_switch("synthetic-approval", at(0, "15:30:00"))
    paper.on_bars([bar(close=50), bar(symbol="SYNB")])
    small, large = paper.manager.by_key("small"), paper.manager.by_key("large")
    assert small.status is OrderStatus.FILLED
    assert paper.equity == 1_000_000 - 5_000 * 50
    assert (large.status, large.filled_quantity) == (OrderStatus.CANCELED, 10_000)
    assert codes(large) == ["kill_switch_tripped"]
    assert paper.reports[-1].timestamp == LATER
    assert paper.verify().passed
