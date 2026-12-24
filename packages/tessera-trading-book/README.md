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
| `guard` | Risk guard: prices, positions and fixed limits in, equal or smaller positions out; sector and volume trims |
| `overlap_guard` | Wider band and lower gross as today's market looks less like the past |
| `envelope` | Dated, versioned input and market checks; the optional name-overlap check |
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

## Graded overlap control

`assess_overlap(overlap, config)` takes a share from 0 to 1 that says how much today's market
resembles the past, from any source. `OverlapGuardConfig` sets a floor, a normal level, the factor
that widens the no-trade band and the share by which target gross falls. No threshold or factor has a default;
`required` is true and `tiers` is empty unless you set them.

| Overlap | Band | Target gross |
|---|---|---|
| At or above the normal level | unchanged | unchanged |
| Between the floor and the normal level | widens in a straight line, through any `tiers` | falls the same way |
| At or below the floor | times the full factor | cut by the full share |
| Missing, not a finite number, or outside 0 to 1 | times the full factor | cut by the full share |

With `required=False` the last row changes nothing, and the result says
`overlap_unavailable_not_required`. The control never starts `hold` or `wind_down`.

`apply_overlap_adjustment` applies the result to a target and the current book, and returns an
`OverlapBook`. What it cuts goes to cash.

- **Sales are made, buys are held back.** Spread over many names, a gross cut can be smaller than the
  band in each one, so names above their scaled target are cut however small the cut. The wider band
  holds back buys only.
- **No jump at the normal level.** The ordinary band can leave the book above its target. That drift
  is removed in step with the gross reduction: none of it at the normal level, all of it at the
  floor. Between the two, gross may therefore be above the scaled target by the drift not yet
  removed. `gross_limit` gives the exact limit. At the floor and below, when `gross_reduction` is
  above 0, it is the gross of the scaled targets.
- **Names above their scaled target are cut first.** Gross over the limit comes out of them, in
  proportion to how far above they are. Only room for names that cannot trade can take a name below
  its scaled target.
- **Lower overlap never means more exposure.** As overlap falls, gross never rises, and no name
  weighs more than the ordinary band would leave. A buy that the wider band stops holding back or
  starts holding back is still a step of its own size, as with any band.
- **Band only.** With `gross_reduction=0`, targets stay as they are and the only effect is that more
  buys are held back. Sales follow the ordinary band and drift is not removed, so this setting does
  not lower the exposure of a book that is already invested.
- **Names that cannot trade.** Pass halted and unpriced names as `untradable`. They keep their current
  weight and the other names are cut to make room. If that is not enough, `shortfall` is the gross
  still over the limit. Without this argument every name is taken as tradable.

`OverlapBook` also has `scaled_target`, `effective_band`, `suppressed_buys` and `forced_cuts` (what was
sold although the widened band alone would have kept it). `widen_band` and `scale_targets` are the two
steps alone. A band of 0 stays 0.

```python
config = OverlapGuardConfig(floor=0.2, normal_level=0.6, band_factor=3.0, gross_reduction=0.5)
adjustment = assess_overlap(0.4, config)  # band times 2, gross times 0.75
adjusted = apply_overlap_adjustment(
    target, current, DEFAULT_BAND_WEIGHT, adjustment, untradable=halted
)
weights = adjusted.weights
```

## Sector and volume trims

`apply_limit_trims` runs on the weights `apply_guard` returns, with `TrimLimits`. It only cuts.

- **Participation.** A position may be at most `max_participation * adv_usd / capital_usd`. This caps
  the position; the limit of the same name in `BookLimits` caps each trade. `adv_usd` is in dollars,
  so multiply a share volume by the price first. A name with no volume, or a volume of 0, may not
  grow. It is listed in `adv_unavailable` and, while held, in `unresolved`.
- **Sector.** The tradable names of a sector over `max_sector_weight` are scaled down in proportion.
  A name with no sector, or every name when no mapping is passed, may not grow. It is listed in
  `unclassified` and, while held, in `unresolved` as `max_sector_weight:unclassified:<symbol>`.
- **Names without a price** are not trimmed and may not grow. A held one counts at its current weight,
  even if the plan sells it or leaves it out. A breach that remains is in `unresolved`. An unpriced
  name that breaches nothing is not listed. A price that is not a finite number of at least 0 is
  refused; leave it out or pass `None` if there is no price.

Each cut is an `InterventionRecord`, and `TrimOutput` is a `GuardOutput`. It holds only the trims' own
cuts, and a `PlanVsActualRecord` has room for one output, so join the two before recording:

```python
output = GuardOutput(
    trimmed.period,
    trimmed.weights,
    guarded.interventions + trimmed.interventions,
    {**guarded.unresolved, **trimmed.unresolved},
)
```

The planner, the replay and the command line run neither this step nor the overlap control: call them
from your own code.

## Name overlap

`check_name_overlap` grades how many held names the target keeps. It compares symbols and has nothing
to do with the overlap control above. Its earlier name, `check_low_overlap`, still works.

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
