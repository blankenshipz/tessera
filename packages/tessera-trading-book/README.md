# tessera-trading-book

The policy engine of the **Trading** platform of Tessera: it turns predicted ranks into one plan
per period. It is a separate distribution; a `tessera-control` install never includes it.

It places no orders, uses no network and estimates nothing. Limits, costs and thresholds are
inputs. Fills in a replay are simulated and labelled so.

| Module | What it does |
|---|---|
| `rank_buffer` | Long-only book: enter in the top 50% by rank, keep to the top 70%. `BookState` carries weights, entry periods and sessions held |
| `weights` | Dollar-volume weights, drift, and the two `turnover_basis` values |
| `band` | 10 bps of NAV no-trade band; entries and exits always trade |
| `legs` | Buys, sells and turnover under the plan's series names, and liquidity buckets |
| `cost` | Flat cost, square-root impact, ADV participation, capacity curve, break-even |
| `constraints` | Position, gross, sector, turnover and participation limits |
| `guard` | Risk guard: prices, positions and fixed limits in, equal or smaller positions out |
| `envelope` | Dated, versioned input and market checks; the optional low-overlap check |
| `do_nothing` | Buy the benchmark once and hold: the floor for book metrics |
| `planner` | `Planner` protocol, `RankBufferPlanner`, `ApprovedPlan` |
| `plan_vs_actual` | Hash-chained records, replay, and what the guard's cuts cost |

## Choices to know about

- **Rounding.** A name is in the top fraction when `rank / count` is at most that fraction, so the
  number of names rounds down. Ties go to the lower symbol.
- **Halted names stay.** A held name that is halted, has an open corporate action or has no price
  cannot be sold, so it is frozen at its weight. A name under the liquidity floor is sold.
- **What limits cut goes to cash.** It is not spread over other names.
- **Soft limits give way to trade limits.** If the turnover or participation limit blocks the
  trades another soft limit wants, the book stays put and the report says `relaxed`. Only
  position, gross and participation limits can be mandatory.
- **A fallback ignores soft limits.** `hold` keeps the book; `wind_down` follows its schedule.
- **The guard's wind-down latches.** Once started it runs to zero until the caller starts a new
  `GuardState`.
- **`turnover_basis` is accounting only.** The book always drifts with prices, and limits, orders
  and returns follow it. On `previous_target`, legs and turnover are measured from the last
  period's weights, so drift counts as turnover, and costs, even when nothing is ordered.
- **A truncated forecast is a coverage failure.** Unless `covered` is given, a name is covered
  when it has a dollar volume and a forecast. This needs an `envelope` with a `universe`; without
  an envelope, held names that lost their forecast are sold.
- **Timing.** A period earns the return of the book held into it, then pays for its own trades.
- **Prices must be adjusted** for splits and distributions, or a split looks like a crash.

## Replay

```sh
tessera trading book replay --input bundle.json --state-dir <state>   # needs the module enabled
python -m tessera_trading_book.cli book replay --input bundle.json    # standalone, no instance
```

The bundle is one JSON object. Unknown fields are refused.

```json
{
  "format": "tessera-trading-book-replay-v1",
  "label": "synthetic",
  "config": {"cost_bps_per_side": 10},
  "limits": {"max_position_weight": 0.5},
  "guard": {"max_drawdown": 0.2, "fallback_mode": "wind_down", "wind_down": [0.5, 0]},
  "envelope": null,
  "periods": [
    {
      "period": "2026-01-05",
      "prices": {"AAA": 10, "BBB": 20},
      "dollar_volume": {"AAA": 1000000, "BBB": 2000000},
      "forecasts": {"AAA": 0.3, "BBB": 0.1}
    }
  ]
}
```

Leave `forecasts` out for a period with no plan; only the guard acts then. The summary goes to
standard output and holds decisions, series, metrics, the do-nothing comparison and the guard's
cost. `--records` adds the full records, which include positions.
