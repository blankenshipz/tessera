"""The fill model, market hours, halts, expiry and short locates."""

from dataclasses import replace
from decimal import Decimal as D

import pytest
from trading_execution_builders import at, bar, broker, calendar, codes, config, order, profile

# isort: split
from tessera_trading_book import impact_bps
from tessera_trading_execution import (
    BarUsage,
    ExecutionRefused,
    MarketBar,
    OrderManager,
    OrderStatus,
    Session,
    SessionCalendar,
    run_events,
    simulate_fill,
)


def fill(intent=None, market=None, name=None, usage=None, **costs):
    manager = OrderManager()
    record, _ = manager.submit(intent or order())
    record = manager.accept(record.order_id, record.intent.submitted_at)
    return simulate_fill(
        record, market or bar(), name or profile(), config(**costs), calendar(), usage
    )


# -- price ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("side", "price"), [("buy", "100.05"), ("sell", "99.95")])
def test_a_market_order_pays_half_the_spread(side, price):
    got = fill(order(side=side), spread_bps=10)
    assert (got.price, got.reference_price) == (D(price), D(100))
    assert (got.spread_cost, got.impact_cost) == (D(5), D(0))


@pytest.mark.parametrize(("side", "price"), [("buy", "100.252"), ("sell_short", "99.748")])
def test_linear_and_square_root_impact_add_to_the_spread(side, price):
    # $1m of a $100m ADV is 1%. In bps: 5 spread + 0.1 * 200 * 0.01 + 1 * 200 * sqrt(0.01).
    got = fill(order(side=side, quantity=10_000), spread_bps=10, linear_coeff="0.1", impact_coeff=1)
    assert got.participation == D("0.01")
    assert got.price == D(price)
    assert (got.spread_cost, got.impact_cost) == (D(500), D(2020))


def test_the_square_root_term_is_the_books():
    got = fill(order(quantity=40_000), impact_coeff="0.7")
    expected = 100 * (1 + impact_bps(0.04, 0.02, 0.7) / 10_000)
    assert float(got.price) == pytest.approx(expected, abs=1e-6)


def test_a_names_own_spread_overrides_the_configs():
    assert fill(name=profile(spread_bps=40), spread_bps=10).price == D("100.2")


def test_costs_explain_the_price_exactly():
    for quantity in (1, 7, 333, 12_345):
        got = fill(order(quantity=quantity), bar(price="33.333333"), spread_bps=7, impact_coeff=1)
        assert got.spread_cost + got.impact_cost == (got.price - got.reference_price) * quantity
        assert got.spread_cost >= 0 and got.impact_cost >= 0


# -- size ----------------------------------------------------------------------------------


def test_participation_caps_one_bar():
    got = fill(order(quantity=50_000), max_participation="0.01")
    assert (got.quantity, got.participation) == (10_000, D("0.01"))


def test_volume_caps_one_bar():
    assert fill(order(quantity=900), bar(volume=1_000), max_volume_share="0.25").quantity == 250
    assert fill(market=bar(volume=0)) is None


def test_earlier_orders_use_up_the_bar():
    usage = BarUsage(notional=D(900_000), quantity=9_000)
    got = fill(order(quantity=50_000), usage=usage, max_participation="0.01", impact_coeff=1)
    assert got.quantity == 1_000
    # Impact is that of everything traded in the bar, not only this order's share of it.
    assert got.price == fill(order(quantity=10_000), impact_coeff=1).price
    assert fill(usage=BarUsage(D(1_000_000), 10_000), max_participation="0.01") is None


def test_a_large_order_is_sliced_over_bars():
    paper = broker(max_participation="0.01")
    paper.submit(order(quantity=25_000))
    seen = []
    for slot in range(3):
        paper.on_bars([bar(slot=slot)])
        record = paper.manager.by_key("k1")
        seen.append((record.filled_quantity, record.status.value))
    assert seen == [
        (10_000, "partially_filled"),
        (20_000, "partially_filled"),
        (25_000, "filled"),
    ]
    assert [f.quantity for f in paper.manager.fills] == [10_000, 10_000, 5_000]


def test_two_orders_in_one_name_share_the_cap():
    paper = broker(max_participation="0.01")
    paper.submit(order("first", quantity=7_000))
    paper.submit(order("second", quantity=7_000))
    paper.on_bars([bar()])
    assert [f.quantity for f in paper.manager.fills] == [7_000, 3_000]


# -- limit prices --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "limit", "market", "price"),
    [
        ("buy", 101, bar(), "100"),  # marketable: the open, not the limit
        ("buy", 99, bar(low=98), "99"),  # the bar comes to it
        ("buy", 99, bar(low="99.5"), None),
        ("sell", 99, bar(), "100"),
        ("sell", 101, bar(high=102), "101"),
        ("sell", 101, bar(high="100.5"), None),
    ],
)
def test_limits(side, limit, market, price):
    got = fill(order(side=side, limit_price=limit), market)
    assert (got and got.price) == (price and D(price))


def test_a_resting_limit_needs_the_far_side_of_the_spread():
    # At 100 bps the ask is the mid times 1.005, so a buy at 99 needs a mid of 98.507.
    assert fill(order(limit_price=99), bar(low="98.6"), spread_bps=100) is None
    got = fill(order(limit_price=99), bar(low="98.5"), spread_bps=100)
    assert (got.price, got.impact_cost) == (D(99), D(0))
    assert got.spread_cost == (got.price - got.reference_price) * got.quantity > 0


def test_a_limit_cuts_the_size_to_what_impact_allows():
    got = fill(order(quantity=50_000, limit_price="100.1"), impact_coeff=1)
    # 10 bps = 200 * sqrt(participation), so 0.25% of ADV: 2,500 shares.
    assert (got.quantity, got.price) == (2_500, D("100.1"))


def test_a_better_limit_never_gets_less_than_a_worse_one_once_marketable():
    """A limit just past the quote must not rest and escape the impact it cannot afford."""
    quote = D("100.05")
    sizes = []
    for step in ("0", "0.0001", "0.002", "0.01", "0.05", "0.5"):
        got = fill(
            order(quantity=50_000, limit_price=quote + D(step)),
            bar(low=99, high=101),
            spread_bps=10,
            impact_coeff=1,
        )
        sizes.append(got.quantity if got else 0)
    assert sizes == sorted(sizes)
    assert (sizes[0], sizes[1], sizes[-1]) == (0, 0, 50_000)


# -- hours, halts and expiry ---------------------------------------------------------------


def test_no_fill_while_halted_then_a_fill_after():
    paper = broker()
    paper.submit(order())
    paper.on_bars([bar(halted=True, price=50)])
    assert paper.manager.fills == ()
    assert paper.marks["SYNA"] == 100  # a halted price is not a mark
    paper.on_bars([bar(slot=1)])
    assert paper.manager.by_key("k1").status is OrderStatus.FILLED


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("13:00:00", "14:00:00"),
        ("14:00:00", "15:00:00"),
        ("20:30:00", "21:30:00"),
        ("21:30:00", "22:00:00"),
    ],
)
def test_no_fill_unless_the_bar_is_inside_a_session(start, end):
    paper = broker()
    paper.submit(order(submitted_at=at(0, "12:00:00"), time_in_force="gtc"))
    paper.on_bars([MarketBar("SYNA", at(0, start), at(0, end), 100, 100, 100, 100, 10**7)])
    assert paper.manager.fills == ()


def test_an_order_cannot_use_a_bar_that_began_before_it():
    paper = broker()
    paper.submit(order(submitted_at=at(0, "14:30:01")))
    paper.on_bars([bar(slot=0)])
    assert paper.manager.fills == ()
    paper.on_bars([bar(slot=1)])
    assert len(paper.manager.fills) == 1


def test_a_day_order_expires_at_its_close_and_keeps_its_partial_fill():
    paper = broker(max_participation="0.01")
    paper.submit(order(quantity=50_000))
    for slot in range(3):
        paper.on_bars([bar(slot=slot)])
    record = paper.manager.by_key("k1")
    assert (record.status, record.filled_quantity) == (OrderStatus.EXPIRED, 30_000)
    assert record.leaves_quantity == 0
    assert codes(record) == ["session_closed"]
    assert paper.reports[-1].timestamp == at(0, "21:00:00")
    paper.on_bars([bar(day=1)])
    assert paper.ledger.positions == {"SYNA": 30_000}


def test_a_day_order_sent_after_the_close_belongs_to_the_next_session():
    paper = broker()
    paper.submit(order(submitted_at=at(0, "21:00:00")))
    paper.advance(at(1, "20:59:59"))
    assert paper.manager.by_key("k1").status is OrderStatus.ACCEPTED
    paper.advance(at(1, "21:00:00"))
    assert paper.manager.by_key("k1").status is OrderStatus.EXPIRED


def test_ioc_expires_after_one_bar_and_gtc_lives_on():
    paper = broker(max_participation="0.01")
    paper.submit(order("ioc", quantity=15_000, time_in_force="ioc"))
    paper.submit(order("gtc", quantity=15_000, time_in_force="gtc"))
    paper.on_bars([bar()])
    ioc = paper.manager.by_key("ioc")
    assert (ioc.status, ioc.filled_quantity) == (OrderStatus.EXPIRED, 10_000)
    assert codes(ioc) == ["ioc_remainder"]
    paper.on_bars([bar(day=1)])
    paper.on_bars([bar(day=1, slot=1)])
    assert paper.manager.by_key("gtc").status is OrderStatus.FILLED


def test_an_order_after_the_last_session_is_rejected():
    assert codes(broker().submit(order(submitted_at=at(3, "21:00:00")))) == ["no_session"]


def test_cancel_stops_fills_and_a_second_cancel_is_refused():
    paper = broker()
    paper.submit(order())
    assert paper.cancel("k1", at(0, "14:10:00")).status is OrderStatus.CANCELED
    paper.on_bars([bar()])
    assert paper.manager.fills == ()
    with pytest.raises(ExecutionRefused, match="order_transition_invalid"):
        paper.cancel("k1", at(0, "17:00:00"))
    with pytest.raises(ExecutionRefused, match="order_unknown"):
        paper.cancel("nothing", at(0, "17:00:00"))


RUNNING, BAR_END = at(0, "15:00:00"), at(0, "16:30:00")


def test_a_cancel_while_a_bar_runs_cannot_undo_the_fill_at_its_open():
    paper = broker()
    paper.submit(order())
    asked = paper.cancel("k1", RUNNING)
    assert asked.status is OrderStatus.ACCEPTED
    [pending] = paper.pending_cancels
    assert (pending.order_id, pending.requested_at) == (asked.order_id, RUNNING)
    paper.on_bars([bar(close=50)])
    assert paper.manager.by_key("k1").status is OrderStatus.FILLED
    assert paper.equity == 1_000_000 - 100 * 50  # the loss is kept
    assert paper.pending_cancels == ()
    assert paper.verify().passed


@pytest.mark.parametrize("tif", ["day", "gtc"])
def test_a_cancel_while_a_bar_runs_stops_what_that_bar_left(tif):
    paper = broker(max_participation="0.01")
    paper.submit(order(quantity=25_000, time_in_force=tif))
    paper.on_bars([bar()])
    paper.cancel("k1", at(0, "17:00:00"))
    paper.cancel("k1", at(0, "17:30:00"))  # the first request stands
    assert [p.requested_at for p in paper.pending_cancels] == [at(0, "17:00:00")]
    paper.on_bars([bar(slot=1)])
    record = paper.manager.by_key("k1")
    assert (record.status, record.filled_quantity) == (OrderStatus.CANCELED, 20_000)
    assert paper.reports[-1].timestamp == at(0, "18:30:00")
    paper.on_bars([bar(slot=2)])
    assert paper.manager.by_key("k1") == record
    assert paper.verify().passed


@pytest.mark.parametrize("tif", ["day", "gtc"])
def test_a_waiting_cancel_is_applied_when_no_bar_that_began_before_it_can_come(tif):
    def asked():
        paper = broker()
        paper.submit(order(time_in_force=tif))
        paper.cancel("k1", RUNNING)
        return paper

    later_bar, closed, halted = asked(), asked(), asked()
    later_bar.on_bars([bar(slot=1)])  # the first bar is missing
    closed.advance(at(0, "21:00:00"))
    halted.on_bars([bar(halted=True)])
    for paper, when in ((later_bar, RUNNING), (closed, RUNNING), (halted, BAR_END)):
        assert paper.manager.by_key("k1").status is OrderStatus.CANCELED
        assert paper.reports[-1].timestamp == when
        assert paper.manager.fills == () == paper.pending_cancels
        assert paper.verify().passed


def test_a_cancel_is_immediate_when_no_running_bar_could_fill_the_order():
    paper = broker(max_participation="0.01")
    paper.submit(order("a", quantity=15_000))
    paper.on_bars([bar()])
    assert paper.cancel("a", BAR_END).status is OrderStatus.CANCELED  # between two bars
    paper.submit(order("b", submitted_at=at(0, "17:00:00")))
    assert paper.cancel("b", at(0, "17:00:00")).status is OrderStatus.CANCELED
    paper.submit(order("c", submitted_at=at(0, "21:00:00")))
    assert paper.cancel("c", at(0, "22:00:00")).status is OrderStatus.CANCELED  # closed


def test_a_replayed_cancel_while_a_bar_runs_fills_first():
    paper = broker(max_participation="0.01")
    refused = run_events(
        paper,
        orders=[order(quantity=15_000)],
        bars=[bar(slot=slot) for slot in range(3)],
        cancels=[("k1", RUNNING)],
    )
    record = paper.manager.by_key("k1")
    assert (refused, record.status, record.filled_quantity) == ([], OrderStatus.CANCELED, 10_000)


def test_overlapping_bars_are_refused_with_their_own_code():
    long_bar = MarketBar(
        "SYNB", at(0, "14:30:00"), at(0, "18:30:00"), 100, 100, 100, 100, volume=10**7
    )
    paper = broker(profile(), profile("SYNB"))
    with pytest.raises(ExecutionRefused, match="same bar intervals") as error:
        run_events(paper, bars=[bar(), long_bar])
    assert error.value.code == "bars_overlap"
    # The same interval twice, one symbol at a time, is an overlap too.
    paper = broker(profile(), profile("SYNB"))
    paper.on_bars([bar()])
    with pytest.raises(ExecutionRefused, match="bars_overlap"):
        paper.on_bars([bar(symbol="SYNB")])


def test_time_only_moves_forward():
    paper = broker()
    paper.on_bars([bar(slot=1)])
    for late in (
        lambda: paper.on_bars([bar(slot=0)]),
        lambda: paper.submit(order()),
        lambda: paper.advance(at(0)),
    ):
        with pytest.raises(ExecutionRefused, match="time_not_monotonic"):
            late()


def test_bars_given_together_must_agree_and_be_known():
    for bars, code in (
        ([bar(), bar()], "input_invalid"),
        ([bar(), bar(slot=1, symbol="SYNB")], "input_invalid"),
        ([bar(symbol="SYNZ")], "symbol_unknown"),
    ):
        with pytest.raises(ExecutionRefused, match=code):
            broker(profile(), profile("SYNB")).on_bars(bars)


@pytest.mark.parametrize(
    "changes", [{"low": 101}, {"high": 99}, {"price": 0}, {"volume": -1}, {"halted": 1}]
)
def test_an_impossible_bar_is_refused(changes):
    with pytest.raises(ExecutionRefused, match="input_invalid"):
        bar(**changes)


def test_a_calendar_must_be_ordered():
    first, second = calendar().sessions[:2]
    for sessions in (
        [],
        [second, first],
        [first, first],
        [replace(first, date="2030-01-01"), first],
    ):
        with pytest.raises(ExecutionRefused, match="input_invalid"):
            SessionCalendar(sessions)
    with pytest.raises(ExecutionRefused, match="input_invalid"):
        Session("2030-01-02", at(0, "21:00:00"), at(0, "14:30:00"))


# -- borrow --------------------------------------------------------------------------------


def short(quantity=100, key="short", **changes):
    return order(key, "sell_short", quantity, **changes)


def test_a_short_needs_a_locate_and_a_borrow():
    assert codes(broker().submit(short())) == ["short_not_locatable"]
    assert codes(broker(profile(borrow_shares=500)).submit(short())) == ["short_not_locatable"]
    record = broker(profile(locatable=True)).submit(short())
    assert codes(record) == ["borrow_insufficient"]
    assert record.status is OrderStatus.REJECTED


def test_a_short_is_rejected_or_sized_down_to_the_borrow():
    name = profile(locatable=True, borrow_shares=60)
    assert codes(broker(name).submit(short())) == ["borrow_insufficient"]
    paper = broker(name, borrow_policy="size_down")
    record = paper.submit(short())
    assert (record.status, record.accepted_quantity) == (OrderStatus.ACCEPTED, 60)
    assert codes(record) == ["borrow_sized_down"]
    paper.on_bars([bar()])
    assert paper.manager.by_key("short").status is OrderStatus.FILLED
    assert paper.ledger.positions == {"SYNA": -60}


def test_open_and_filled_shorts_use_the_borrow_and_covering_returns_it():
    paper = broker(profile(locatable=True, borrow_shares=100))
    paper.submit(short(60, "a"))
    assert codes(paper.submit(short(60, "b"))) == ["borrow_insufficient"]  # a is open
    paper.on_bars([bar()])
    later = at(0, "16:30:00")
    assert codes(paper.submit(short(60, "c", submitted_at=later))) == ["borrow_insufficient"]
    paper.submit(order("cover", "buy_to_cover", 60, later))
    paper.on_bars([bar(slot=1)])
    again = paper.submit(short(100, "d", submitted_at=at(0, "18:30:00")))
    assert again.status is OrderStatus.ACCEPTED


# -- sides ---------------------------------------------------------------------------------


def test_no_side_crosses_zero():
    paper = broker(profile(locatable=True, borrow_shares=1_000))
    assert codes(paper.submit(order("s0", "sell"))) == ["position_insufficient"]
    assert codes(paper.submit(order("c0", "buy_to_cover"))) == ["position_insufficient"]
    paper.submit(order("buy"))
    assert codes(paper.submit(short(key="open"))) == ["position_side_mismatch"]
    paper.on_bars([bar()])
    later = at(0, "16:30:00")
    held = paper.submit(short(key="held", submitted_at=later))
    assert codes(held) == ["position_side_mismatch"]
    assert paper.submit(order("s1", "sell", 70, later)).status is OrderStatus.ACCEPTED
    # The first sale is still open, so only 30 of the 100 are left to sell.
    assert codes(paper.submit(order("s2", "sell", 31, later))) == ["position_insufficient"]
    assert paper.submit(order("s3", "sell", 30, later)).status is OrderStatus.ACCEPTED


def test_an_unknown_symbol_is_rejected():
    assert codes(broker().submit(order(symbol="SYNZ"))) == ["symbol_unknown"]
