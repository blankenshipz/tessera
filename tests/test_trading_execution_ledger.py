"""Cash, settlement, lots, PnL and the invariants, by hand and over random scenarios."""

import random
from dataclasses import replace
from decimal import Decimal as D

import pytest
from trading_execution_builders import DAYS, SLOTS, at, bar, broker, calendar, order, profile

# isort: split
from tessera_trading_execution import (
    ExecutionRefused,
    FillEvent,
    OrderStatus,
    PendingSettlement,
    PortfolioLedger,
    Side,
    check_invariants,
    run_events,
)

MARKS = {"SYNA": D(12)}


def fill(number, side, quantity, price, *, reference=None, fee=0, day=0) -> FillEvent:
    price, reference = D(str(price)), D(str(price if reference is None else reference))
    return FillEvent(
        fill_id=f"fill-{number}",
        sequence=number,
        order_id="order-1",
        symbol="SYNA",
        side=Side(side),
        quantity=quantity,
        price=price,
        reference_price=reference,
        spread_cost=abs(price - reference) * quantity,
        impact_cost=D(0),
        fee=D(str(fee)),
        participation=D(0),
        trade_date=DAYS[day],
        timestamp=at(day, "16:30:00"),
    )


def ledger(*fills, cash=10_000, **changes) -> PortfolioLedger:
    found = PortfolioLedger(cash, calendar(), **changes)
    for one in fills:
        found.apply(one)
    return found


def failed(book, fills, marks=None) -> list[str]:
    return [c.name for c in check_invariants(book, fills, marks or MARKS) if not c.passed]


def test_lots_close_first_in_first_out():
    fills = [fill(1, "buy", 100, 10), fill(2, "buy", 100, 11), fill(3, "sell", 150, 13, fee=2)]
    book = ledger(*fills)
    assert [(c.lot_id, c.quantity, c.realized_pnl) for c in book.closed_lots] == [
        ("fill-1", 100, 300),
        ("fill-2", 50, 100),
    ]
    assert [(lot.lot_id, lot.quantity) for lot in book.lots] == [("fill-2", 50)]
    now = book.summary(MARKS)
    assert (now.realized_pnl, now.unrealized_pnl, now.fees) == (400, 50, 2)
    assert now.cash == 10_000 - 1_000 - 1_100 + 1_950 - 2
    assert now.equity_change == 448
    assert failed(book, fills) == []


def test_a_short_earns_when_the_price_falls():
    fills = [fill(1, "sell_short", 100, 15), fill(2, "buy_to_cover", 40, 10)]
    book = ledger(*fills)
    now = book.summary(MARKS)
    assert now.positions == {"SYNA": -60}
    assert (now.realized_pnl, now.unrealized_pnl) == (200, 180)
    assert (now.holdings_value, now.equity) == (-720, 10_380)
    assert failed(book, fills) == []


def test_slippage_separates_reference_pnl_from_fill_pnl():
    fills = [
        fill(1, "buy", 100, "10.1", reference=10, fee=1),
        fill(2, "sell", 100, "11.9", reference=12, fee=1),
    ]
    now = ledger(*fills).summary({})
    assert (now.reference_pnl, now.slippage, now.fees) == (200, 20, 2)
    assert now.realized_pnl == 180
    assert now.equity_change == 178


def test_cash_settles_one_session_later_with_its_fee():
    book = ledger(fill(1, "buy", 100, 10, fee=3), fill(2, "sell", 50, 12, day=1))
    assert (book.cash, book.settled_cash, book.unsettled_cash) == (9_597, 10_000, -403)
    book.settle_through(DAYS[0])
    assert book.settled_cash == 10_000
    book.settle_through(DAYS[1])
    assert (book.settled_cash, book.unsettled_cash) == (8_997, 600)
    book.settle_through(DAYS[2])
    assert (book.settled_cash, book.pending) == (book.cash, ())


def test_settlement_counts_sessions_and_then_weekdays():
    days = calendar()
    assert days.settlement_date("2030-01-04") == "2030-01-07"  # over a weekend
    assert days.settlement_date("2030-01-02", 2) == "2030-01-04"
    assert days.settlement_date("2030-01-07", 5) == "2030-01-14"  # past the calendar
    assert days.settlement_date("2030-01-02", 0) == "2030-01-02"


def test_the_broker_settles_when_the_next_session_opens():
    paper = broker()
    paper.submit(order())
    paper.on_bars([bar()])
    paper.advance(at(1, "14:29:59"))
    assert paper.ledger.settled_cash == 1_000_000
    paper.advance(at(1, "14:30:00"))
    assert paper.ledger.settled_cash == paper.ledger.cash == 990_000


def test_same_day_settlement_leaves_nothing_pending():
    paper = broker(settlement_days=0)
    paper.submit(order())
    paper.on_bars([bar()])
    assert paper.ledger.pending == ()
    assert paper.ledger.settled_cash == 990_000


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        (fill(1, "buy", 1, 10), "fill_out_of_order"),
        (fill(2, "sell", 101, 10), "position_mismatch"),
        (fill(2, "buy_to_cover", 1, 10), "position_mismatch"),
        (fill(2, "sell_short", 1, 10), "position_mismatch"),
    ],
)
def test_a_refused_fill_changes_nothing(bad, code):
    book = ledger(fill(1, "buy", 100, 10))
    before = book.summary(MARKS), book.lots, book.pending
    with pytest.raises(ExecutionRefused, match=code):
        book.apply(bad)
    assert (book.summary(MARKS), book.lots, book.pending) == before
    book.apply(fill(2, "sell", 100, 10))  # and does not use up the fill's number


def test_a_missing_mark_is_refused():
    with pytest.raises(ExecutionRefused, match="mark_missing"):
        ledger(fill(1, "buy", 1, 10)).summary({})


@pytest.mark.parametrize(
    ("field", "names"),
    [
        (
            "cash",
            {
                "cash_conservation",
                "settlement",
                "equity_from_fill_prices",
                "equity_from_reference_prices",
            },
        ),
        ("settled_cash", {"settlement", "settlement_schedule"}),
        ("realized_pnl", {"equity_from_fill_prices"}),
        ("reference_realized_pnl", {"equity_from_reference_prices"}),
        ("spread_cost", {"equity_from_reference_prices", "slippage_attribution"}),
        ("buy_notional", {"turnover"}),
        ("sell_notional", {"turnover"}),
    ],
)
def test_the_checker_names_what_a_wrong_cent_breaks(field, names):
    fills = [fill(1, "buy", 100, 10), fill(2, "sell", 50, 12)]
    book = ledger(*fills)
    setattr(book, field, getattr(book, field) + D("0.01"))
    assert set(failed(book, fills)) == names


def test_the_checker_finds_a_lost_or_foreign_fill():
    fills = [fill(1, "buy", 100, 10), fill(2, "buy", 1, 10)]
    broken = set(failed(ledger(fills[0]), fills))
    assert {"cash_conservation", "positions", "turnover"} <= broken


def traded_paper():
    """Two buys, on the first and the second day; only the first has settled."""
    paper = broker()
    for day in (0, 1):
        paper.submit(order(f"k{day}", submitted_at=at(day)))
        paper.on_bars([bar(day=day)])
    assert paper.verify().passed
    assert len(paper.ledger.pending) == 1
    return paper


def wrong_checks(paper) -> set[str]:
    return {check.name for check in paper.verify().checks if not check.passed}


def test_verify_finds_cash_settled_early():
    paper = traded_paper()
    paper.ledger.settle_through("2035-01-01")
    assert wrong_checks(paper) == {"settlement_schedule"}


@pytest.mark.parametrize(
    "change", [{"settles_on": DAYS[3]}, {"fill_id": "fill-000001"}, {"amount": D(-1)}]
)
def test_verify_finds_a_changed_pending_settlement(change):
    paper = traded_paper()
    paper.ledger._pending = [replace(paper.ledger.pending[0], **change)]
    assert "settlement_schedule" in wrong_checks(paper)


def test_verify_finds_cash_that_never_settled():
    paper = traded_paper()
    [settled] = [f for f in paper.manager.fills if f.trade_date == DAYS[0]]
    paper.ledger.settled_cash += settled.notional
    paper.ledger._pending.append(PendingSettlement(settled.fill_id, DAYS[1], -settled.notional))
    assert wrong_checks(paper) == {"settlement_schedule"}


def test_verify_finds_dollars_traded_on_the_wrong_date():
    paper = traded_paper()
    traded = paper.ledger.traded_by_date
    traded[DAYS[1]] += traded.pop(DAYS[0])
    assert wrong_checks(paper) == {"turnover"}


@pytest.mark.parametrize(
    ("change", "names"),
    [
        ({"status": OrderStatus.CANCELED}, {"order_reports"}),
        ({"accepted_quantity": 90}, {"order_reports"}),
        ({"last_sequence": 1}, {"order_reports"}),
        ({"filled_quantity": 99}, {"order_fills", "order_reports"}),
        ({"filled_notional": D(9_000)}, {"order_fills", "order_reports"}),
        # Too small to move the average price, so only the fills show it.
        ({"filled_notional": D("10000.000001")}, {"order_fills"}),
    ],
)
def test_verify_finds_an_order_that_disagrees_with_its_reports(change, names):
    paper = traded_paper()
    record = paper.manager.by_key("k0")
    paper.manager._orders[record.order_id] = replace(record, **change)
    assert wrong_checks(paper) == names


def test_verify_finds_a_lost_order():
    paper = traded_paper()
    del paper.manager._orders[paper.manager.by_key("k0").order_id]
    assert wrong_checks(paper) == {"order_reports"}


def random_run(seed: int):
    """Random walks, sides, order types, halts, cancels and caps; invented from ``seed``."""
    rng = random.Random(seed)
    symbols = ("SYNA", "SYNB", "SYNC")
    paper = broker(
        *(
            profile(
                s,
                adv_usd=rng.randint(10**6, 10**8),
                sigma=str(round(rng.uniform(0.005, 0.05), 6)),
                locatable=rng.random() < 0.8,
                borrow_shares=rng.randint(0, 5_000),
            )
            for s in symbols
        ),
        limits={"max_gross": "1.5", "max_position_weight": "0.6", "max_drawdown": "0.02"},
        spread_bps=str(round(rng.uniform(0, 50), 3)),
        impact_coeff=str(round(rng.uniform(0, 2), 3)),
        linear_coeff=str(round(rng.uniform(0, 2), 3)),
        max_participation=str(round(rng.uniform(0.001, 0.05), 6)),
        max_volume_share="0.2",
        fee_bps_per_side="0.7",
        fee_per_share="0.0035",
        borrow_policy=rng.choice(["reject", "size_down"]),
    )
    price = dict.fromkeys(symbols, 100.0)
    bars, orders, cancels = [], [], []
    for day in range(len(DAYS)):
        for slot, (start, _) in enumerate(SLOTS):
            for s in symbols:
                opened = price[s]
                price[s] = max(1.0, opened * (1 + rng.gauss(0, 0.02)))
                high, low = max(opened, price[s]) * 1.005, min(opened, price[s]) * 0.995
                fields = {"price": opened, "high": high, "low": low, "close": price[s]}
                bars.append(
                    bar(
                        day,
                        slot,
                        s,
                        halted=rng.random() < 0.1,
                        volume=rng.randint(0, 50_000),
                        **{k: round(v, 6) for k, v in fields.items()},
                    )
                )
            for _ in range(4):
                key, limited = f"key-{len(orders)}", rng.random() < 0.5
                s = rng.choice(symbols)
                extra = {"limit_price": round(price[s] * rng.uniform(0.98, 1.02), 4)}
                orders.append(
                    order(
                        key,
                        rng.choice(list(Side)),
                        rng.randint(1, 4_000),
                        at(day, start),
                        s,
                        time_in_force=rng.choice(["day", "ioc", "gtc"]),
                        **(extra if limited else {}),
                    )
                )
                if rng.random() < 0.2:
                    cancels.append((key, at(day, "20:00:00")))
    refused = run_events(paper, orders=orders, bars=bars, cancels=cancels)
    return paper, refused


def test_the_identities_hold_over_random_scenarios():
    fills = sides = 0
    seen = set()
    for seed in range(25):
        paper, _ = random_run(seed)
        broken = [(c.name, c.difference) for c in paper.verify().checks if not c.passed]
        assert broken == [], f"seed {seed}"
        assert [r.sequence for r in paper.reports] == list(range(1, len(paper.reports) + 1))
        for one in paper.manager.fills:
            limit = paper.manager.get(one.order_id).intent.limit_price
            assert limit is None or (one.price - limit) * one.side.sign <= 0
            assert one.participation <= paper.config.max_participation
        for name, held in paper.ledger.positions.items():
            assert held >= -paper.profiles[name].borrow_shares
        fills += len(paper.manager.fills)
        seen |= {one.side for one in paper.manager.fills}
        sides = len(seen)
    # The scenarios really trade, on every side.
    assert fills > 200 and sides == 4


def test_the_same_scenario_gives_the_same_chain():
    (first, refused), (second, again) = random_run(7), random_run(7)
    assert first.reports == second.reports
    assert first.reconcile() == second.reconcile()
    assert refused == again
    assert random_run(8)[0].reports[-1].report_digest != first.reports[-1].report_digest
