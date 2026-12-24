# Trading paper execution

The optional `tessera-trading-execution` package simulates what happens after a plan becomes orders:
it checks each order against risk limits, fills it from market bars you supply, and keeps a cash and
position ledger you can verify. **It never sends an order.** All example data is synthetic.

It is a simulator for research, not evidence of what a broker would have done. For the Trading
module itself see [Trading module v1](trading-module-v1.md). The tournament package there has its own,
simpler paper execution at the next open; the two do not share records.

## Modes and the paper-only guarantee

| Mode | Meaning |
|---|---|
| `paper` | Simulated fills from the bars you supply |
| `shadow_live` | The same arithmetic, labelled as run on bars you took from a current feed |
| `live` | Always refused |

The package has no network code, no broker interface and no setting that changes this. A `live`
request is refused with one of these codes, all marked as needing an owner:

| Code | When |
|---|---|
| `live_mode_not_available` | the default: live plugins are switched off |
| `live_plugin_not_registered` | plugins are switched on, but none is named |
| `live_execution_not_implemented` | both are set; there is still no path that sends an order |
| `execution_mode_unknown` | any other mode |

`LiveGate` holds the switch and the plugin's name for a future extension. It holds no code to call.
Every result carries `"authorizes_live_trading": false` and every report `"simulated": true`.

## Install and run

```sh
pip install ./packages/tessera-trading ./packages/tessera-trading-book \
    ./packages/tessera-trading-execution
```

Replay the packaged synthetic example, without an instance:

```sh
python -m tessera_trading_execution.cli execution replay --example --verify
```

With Trading enabled on an instance, the same command is part of `tessera`:

```sh
tessera trading execution --state-dir <state> replay --input scenario.json --verify
```

| Option | Effect |
|---|---|
| `--input FILE` | the scenario; `-` reads standard input |
| `--example` | the packaged scenario; `execution example` prints it as a starting point |
| `--verify` | run twice, check every invariant, and exit 1 if a check fails |
| `--expected-head DIGEST` | with `--verify`: also compare the report chain with an earlier run |

The result is JSON on standard output: execution reports, orders, refused requests, the
reconciliation, lots, pending settlements, pending cancels, kill-switch events and the checks. Nothing is written to
disk. The exit code is 0 on success, 1 when `--verify` finds a failure, and 2 when the input is
refused, with `code: detail` on standard error. The same input always gives the same output.

A scenario is one JSON object. Unknown fields are refused. Numbers may be JSON numbers or strings.

| Field | Content |
|---|---|
| `format` | `tessera-trading-execution-scenario-v1` |
| `mode` | `paper` or `shadow_live` |
| `starting_cash`, `settlement_days` | dollars; sessions until cash settles (default 1) |
| `config` | the fill model's inputs, below |
| `limits` | the risk limits, below; without it there are none |
| `sessions` | `date`, `open`, `close` of each session; times are UTC, like `2030-01-02T14:30:00Z` |
| `symbols` | `symbol`, `adv_usd`, `sigma`, `reference_price`; optional `spread_bps`, `locatable`, `borrow_shares` |
| `orders` | `idempotency_key`, `symbol`, `side`, `quantity`, `submitted_at`; optional `order_type`, `limit_price`, `time_in_force` |
| `cancels` | `idempotency_key`, `timestamp` |
| `bars` | `symbol`, `start`, `end`, `open`, `high`, `low`, `close`, `volume`; optional `halted` |
| `label`, `end` | optional: a description; when to stop the clock (default: the last close) |

At one instant, bars that just ended are processed first, then cancels, then orders. Callers of
`PaperBroker` must keep that order too, above all at a session's close, where `day` orders expire.

All symbols share one set of bar intervals. Bars with the same start and end are processed together, a
symbol may be missing from an interval, and intervals must not overlap. For example, a two-hour bar of
one symbol and a four-hour bar of another from the same time are refused with `bars_overlap`, and the
replay stops.

## Order lifecycle

```text
new -> accepted -> partially_filled -> filled | canceled | expired
new | accepted -> rejected          accepted -> filled | canceled | expired
```

`filled`, `canceled`, `rejected` and `expired` are final. Any other change is refused with
`order_transition_invalid`.

- **Sides:** `buy`, `sell`, `sell_short`, `buy_to_cover`. `sell` closes a long and `buy_to_cover`
  closes a short. No order crosses zero, counting open orders.
- **Types:** `market` and `limit`.
- **Time in force:** `day` expires at its session's close. `ioc` gets one bar. `gtc` stays open. An
  order sent after a close belongs to the next session.
- **Cancels:** an order may already have filled at the open of a bar that is still running, and that
  shows only when the bar arrives. So a cancel sent inside a session waits for such a bar: the bar
  fills the order first, and what is left is canceled at the bar's end. If the bar fills everything,
  the order ends `filled` and the cancel does nothing. Until then the order is open, counts towards
  the limits and is listed in `pending_cancels`. If no such bar comes, the cancel takes effect at its
  own time, once a later bar arrives or the session closes. A cancel is immediate when no running bar
  could fill the order: outside a session, or exactly when the last bar ended.
- **Idempotency:** sending the same key with the same terms again returns the existing order,
  whatever its state, and writes nothing. The submission time is not one of the terms. The same key
  with other terms is refused (`idempotency_conflict`).
- **Reports:** each change writes one execution report. Sequence numbers go up by one, and each
  report holds the digest of the one before, so an edited report shows. A missing tail does not;
  keep the chain head and compare it with `--expected-head`.

## Fill model

An order can fill only in a bar that starts at or after its submission, lies wholly inside a session
and is not halted. The bar's open is taken as the mid price. In basis points, a marketable order pays

```text
spread_bps / 2  +  10,000 * sigma * (linear_coeff * p  +  impact_coeff * sqrt(p))
```

where `p` is the dollars traded in that name in that bar, this fill included, over `adv_usd`.
`sigma` is a fraction (0.02 is 2%). The square-root term is the one `tessera-trading-book` uses. The
coefficients are inputs; nothing estimates them. Prices round against the order.

| `config` field | Meaning |
|---|---|
| `spread_bps` | full bid-ask spread; a symbol may override it |
| `impact_coeff`, `linear_coeff` | impact coefficients; the linear one defaults to 0 |
| `max_participation` | most dollars traded in a name per bar, as a fraction of its ADV |
| `max_volume_share` | most shares per bar, as a fraction of the bar's volume (default 1) |
| `fee_bps_per_side`, `fee_per_share` | fees; default 0 |
| `borrow_policy` | `reject` (default) or `size_down` |

What the caps leave over waits for the next bar, so a large order is filled in slices. Orders in one
name share the caps in the order they were accepted.

**Limit orders** never fill past their limit. If impact would take the price past it, the fill is cut
to the size that still meets it, possibly to nothing. If the open does not reach the limit but the bar
trades through it by half the spread, the order fills at its limit with no impact.

**Short sales** need `locatable` and enough `borrow_shares`, the most shares the account may be short
in that name. Open and filled shorts both use it.

## Ledger and invariants

Cash moves on the trade date and settles `settlement_days` sessions later; until then it is unsettled.
Lots close first in, first out. Slippage is split into spread and impact, and fees are separate.
Money is decimal with six places, so the identities are exact; the tolerance is 0.000001.

| Check | Identity |
|---|---|
| `cash_conservation` | cash change == sells - buys - fees |
| `settlement` | settled + unsettled cash == cash |
| `settlement_schedule` | each fill's cash is pending until its due session opens, and settled from then on |
| `positions` | each position == the sum of its signed fills |
| `equity_from_fill_prices` | equity change == realized + unrealized PnL - fees |
| `equity_from_reference_prices` | equity change == reference PnL - slippage - fees |
| `slippage_attribution` | spread + impact cost == the slippage of the fills |
| `fees` | total == that of the fills |
| `turnover` | buys and sells, and traded dollars on each date, == those of the fills |
| `report_chain` | sequence, digests and transitions hold, and each fill's costs == its slippage |
| `order_fills` | each order's filled quantity and notional == the sums of its fills |
| `order_reports` | each order's status, quantities, average price and reasons == its last report |

A fill whose spread and impact costs do not add up to its slippage is refused with
`fill_cost_mismatch`.

Realized and unrealized PnL use fill prices, so they already include slippage. `reference_pnl` uses
the mid prices instead: it is the PnL the same trades would have had at no cost.

## Risk checks and rejection codes

A rejection has a stable `code`, a `message`, `requires_escalation`, and where it applies the `limit`
with its `observed` and `allowed` values. An order that breaks several limits gets every reason,
always in the order below. A value equal to its limit passes, and `observed` is rounded up, so it is
always above `allowed`.

| Code | `limits` field | Needs an owner |
|---|---|---|
| `kill_switch_tripped` | `max_drawdown` | yes |
| `equity_not_positive` | none | yes |
| `max_order_notional_exceeded` | `max_order_notional` (dollars) | yes |
| `max_order_participation_exceeded` | `max_order_participation` (fraction of ADV) | yes |
| `max_position_weight_exceeded` | `max_position_weight` (fraction of equity) | yes |
| `max_gross_exceeded` | `max_gross` (fraction of equity) | yes |
| `max_net_exceeded` | `max_net` (fraction of equity, either way) | yes |
| `max_daily_turnover_exceeded` | `max_daily_turnover` (fraction of the session's opening equity) | yes |

Turnover is counted in `turnover_convention`: `half_sum` (default) or `sum_abs`. No limit has a
default value: one you leave out is not checked. Open orders count as filled when they add exposure
and not when they reduce it.

These are checked before the limits, and the first that applies is the only reason:

| Code | Meaning |
|---|---|
| `symbol_unknown` | the scenario has no such symbol |
| `no_session` | no session is left to trade in |
| `position_insufficient` | a closing order is larger than what is left to close |
| `position_side_mismatch` | an opening order is against an opposite position or open order |
| `short_not_locatable` | the name has no locate |
| `borrow_insufficient` | the borrow is too small |

Three codes are notes on orders that were not rejected: `borrow_sized_down`, `session_closed` and
`ioc_remainder`.

**Kill switch.** When a bar ends with equity more than `max_drawdown` below its peak, the switch trips.
Open orders that add risk are canceled and new ones rejected. `sell` and `buy_to_cover` stay allowed,
and the turnover cap no longer applies to them, so the book can be unwound; the order-size limits
still apply. The switch stays tripped if equity recovers. `trip_kill_switch` in Python trips it by
hand: new risk is refused at once, and open orders are canceled as described under cancels above, so a
running bar may fill them first. Only `reset_kill_switch` clears it. That call needs an approval reference, which is recorded and **not** checked: your approval flow
must check it first. `requires_escalation` is likewise advice to such a flow. The package neither
requests an approval nor reads one back.

## Limitations

- No margin model and no cash check when an order fills. Cash may go negative, and nothing is charged
  for it. `max_gross` of 1 does not rule this out: it is checked at submission, at the last mark and
  before costs, so fees, slippage and price gaps can still take cash below zero. Use a lower limit to
  leave room.
- No borrow fee, financing, dividend, split or other corporate action. Do not replay across one.
- The spread is constant and the bar's open is the only price a marketable order sees.
- Resting limit orders ignore queue position and impact, which is optimistic for large ones.
- Impact does not carry over from one bar to the next or move the supplied prices.
- Limits are checked when an order is submitted, at the last mark. Later price moves are caught only by
  the kill switch, which looks when a bar ends.
- Past the last session you list, settlement dates count weekdays and know no holidays.
- State lives in memory. A run is reproduced from its scenario, not resumed.
- `shadow_live` fetches nothing and does not check how current the bars are.

Tests: `tests/test_trading_execution_*.py`.
