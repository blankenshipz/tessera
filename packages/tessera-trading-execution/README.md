# tessera-trading-execution

Simulated order execution for the **Trading** platform of Tessera. It is a separate distribution; a
`tessera-control` install never includes it.

**Paper and shadow-live only.** It sends no order anywhere, has no network code and has no broker
interface to implement. A live mode is refused, whatever the settings.

| Module | What it does |
|---|---|
| `modes` | `paper`, `shadow_live`, and the refusal of `live` and unknown modes |
| `orders` | Order lifecycle, idempotency keys, hash-chained execution reports |
| `simulator` | Fills from bars: spread, impact, participation cap, limits, sessions, halts |
| `risk` | Pre-trade limits with coded reasons, and the drawdown kill switch |
| `ledger` | Cash, T+1 settlement, first-in-first-out lots, PnL, cost attribution, invariants |
| `broker` | `PaperBroker`: all of the above on one forward-only clock |
| `cli` | `tessera trading execution`: replay a JSON scenario and verify it |

The square-root impact and the turnover conventions are those of `tessera-trading-book` and
`tessera-trading`. The full description, with every rejection code, is in
`docs/trading-paper-execution.md` in the source tree.

## Choices to know about

- **Money is `Decimal` with six places** and quantities are whole shares, so the ledger's
  identities hold exactly. The checks allow one last decimal place (0.000001).
- **No limit has a default.** An empty `RiskLimits()` allows everything, including buying with cash
  the account does not have. `max_gross` of 1 keeps orders within equity, but it is checked at
  submission, at the last mark and before costs. Fees, slippage and price gaps can still make cash
  negative; use a lower limit to leave room.
- **An order never fills from a bar that began before it.** It is checked against the last
  completed bars.
- **A cancel cannot undo a fill.** While a bar may be running, a cancel or a kill-switch trip by
  hand waits for that bar: it fills the order first, and the rest is canceled when it ends.
- **All symbols share one set of bar intervals**, which must not overlap.
- **A resting limit order fills with no impact** when a bar trades through it. That is optimistic
  for large orders; `max_participation` and `max_volume_share` bound it.
- **The kill switch latches** until an owner resets it, and looks at equity only when a bar ends.
- **An approval is recorded, not checked.** Verify it before calling `reset_kill_switch`.

## Use

```python
broker = PaperBroker(
    starting_cash="1000000",
    profiles=[SymbolProfile("SYNA", adv_usd=9_000_000, sigma="0.02", reference_price=50)],
    calendar=SessionCalendar(
        [Session("2030-01-02", "2030-01-02T14:30:00Z", "2030-01-02T21:00:00Z")]
    ),
    config=SimulatorConfig(spread_bps=10, impact_coeff="0.5", max_participation="0.01"),
    limits=RiskLimits(max_gross=1, max_drawdown="0.1"),
)
record = broker.submit(OrderIntent("key-1", "SYNA", "buy", 1000, "2030-01-02T14:00:00Z"))
broker.on_bars([bar])  # a MarketBar, once its interval has ended
broker.reconcile()
assert broker.verify().passed
```

```sh
tessera trading execution --state-dir <state> replay --input scenario.json --verify
python -m tessera_trading_execution.cli execution replay --example --verify   # no instance
```

## Tests

They are in the source tree's root `tests/` and use invented data only:

```sh
python -m pytest tests/test_trading_execution_*.py
```
