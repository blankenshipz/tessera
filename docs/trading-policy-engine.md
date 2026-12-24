# Trading policy engine

How `packages/tessera-trading-policy/` turns forecasts into one long-only plan per period, and how
to run it beside two simpler books. It places no orders and has no live mode: every record says
`"mode": "dry_run"` or `"paper"`, and `"live_execution": "disabled"`.

It is an alternative to the rank-buffer planner of `packages/tessera-trading-book/`. It uses the same
planner protocol, limits, accounting and plan format.

## Run the comparison

```sh
tessera trading policy --state-dir <state> compare --seed 0
python -m tessera_trading_policy.cli policy compare --seed 0    # standalone, no instance
```

This makes a synthetic tape, runs the policy, rank-buffer and do-nothing books on it and prints
JSON. Equal arguments print equal bytes.

| Option | Meaning |
|---|---|
| `--seed`, `--names`, `--periods` | The tape. Defaults: 0, 12, 20 |
| `--edge` | Return planted per unit of signal, default 0.002. At 0 the forecast has nothing to say |
| `--spec FILE` | A JSON policy spec, instead of the benchmark's own settings |
| `--spec-digest SHA256` | Refuse the spec unless this is its digest |
| `--records` | Also print every decision record |

The tape is made up. A result on it shows that the engine works, not that it earns anything. The
benchmark settings were chosen by hand, and on some tapes the rank-buffer book does better.

The tape has 1-session rank scores, quantiles for both horizons and no past outcomes. With
`--spec`, `pinned_rank` therefore has no view beyond period 1, and `calibrated_rank` always holds.

`inputs` in the output says where the forecasts came from: `synthetic`, `supplied`, `mixed`, or
`none` when no period has one. Periods without a forecast are not counted.

## One decision

1. **Check the inputs.** Forecast rows share one as-of time and one target. A row, return or past
   outcome known after the cutoff is refused, not dropped. So is a return or quantile above 1000
   (100,000%) in size. An outcome must be known after its forecast. A forecast made at or
   after 17:30 UTC is taken as made after the close, and its outcome must be known at least the
   horizon in calendar days later. An earlier one may count that day's session, so one day less is
   enough. This is a lower bound, without a trading calendar.
2. **Expected returns.** `return_source` picks the 50% quantile, a rank times a scale fixed in the
   spec, or a rank times a slope fitted on outcomes already known. Planning period 1 uses the
   1-session forecast. Later periods share what the 5-session forecast adds, or 0 without one.
   A 5-session forecast counts only if it has the rows the source reads: quantiles for the first
   source, rank scores for the other two.
3. **Uncertainty.** The width of the 10% to 90% range, as a standard deviation per session.
4. **Risk.** A one-factor covariance from trailing returns, shrunk, and positive by construction.
5. **Solve** over 2 or 3 periods, and use the first only.
6. **Bands.** A change smaller than the name's band is not traded. Bands widen with uncertainty.
   Entries and exits always trade, and small sells may trade to fund buys.
7. **Limits.** The book's own limit check has the last word.
   Position, gross and participation limits are soft unless listed in `mandatory`; sector and
   turnover limits are always soft. After drift, a plan can stay above a soft limit, and its
   constraint report then says `relaxed`.
   A fallback plan checks mandatory limits only, so its report does not list soft limits it
   exceeds.
8. **Schedule.** Trades are split into TWAP or VWAP slices under a participation cap. This is a
   statement of intent; nothing sends it anywhere.

### Forecast time and cutoff

A forecast may be older than the cutoff. It is used, and its age stays visible: the plan's `as_of`
is the forecast's own time, as in the rank-buffer planner, and a decision record has both
`forecast_as_of` and `cutoff`. The engine sets no age limit itself. To hold on old inputs, use the
book's envelope with `max_input_age_sessions`; it checks the age that the caller supplies.

### Objective

The solver maximizes, summed over the planning periods:

```
expected return - risk_aversion * variance - uncertainty_aversion * sum(uncertainty * weight)
  - (cost + turnover penalty) * sum(|change in weight|)
```

Weights are never negative and sum to at most 1. The turnover penalty steers the plan and is not
charged as a cost. The solver is deterministic and approximate. `solver_tolerance` bounds its
residuals, in weight. It does not bound the distance to the optimum, which can be larger.

## When it holds instead

A plan is complete or it is a fallback. `fallback_reason` says why:

| Reason starts with | Cause |
|---|---|
| `solver:` | The solver stopped early or the problem has no feasible answer |
| `inputs:` | Too little return history or too few past outcomes |
| `infeasible:` | A mandatory limit cannot be met |
| `envelope:` | The book's operating envelope failed |
| `low_overlap` | The envelope's overlap rule asked for a hold |

The fallback keeps the drifted book, with only the sales that mandatory limits force. An envelope can
ask for a wind-down instead. When every expected return is 0, the status is `no_signal` and no trade
is driven by the forecast; limits and names that may no longer be held can still cause sales.

## Scenarios

Each solved decision also records how three candidates do on seeded scenarios: holding, the
solver's path, and the approved plan held. Scenarios are drawn from the forecast's uncertainty and
the risk model, then shifted so that their mean is the return forecast. They describe risk and add
no return view. They carry the label `model_derived`, no weight depends on them, and no model output
is fed back into a forecaster.

## Checking the records

Each decision record holds the digest of the one before it. `verify_decisions(records)` checks the
digests, order, format and mode. Records missing from the end cannot be seen from the chain alone:
keep the `chain` head and length that the run printed, and pass them as `expected_head` and
`expected_length`.

## Spec

These fields have no default: `risk_aversion`, `uncertainty_aversion`, `cost_bps_per_side`,
`turnover_penalty_bps` and `return_source`. Every other setting has its default in
`tessera_trading_policy.spec.PolicySpec`. All of them are in the digest and in the printed `spec`.
Unknown fields are refused.

## Refusals

| Code | Meaning |
|---|---|
| `live_execution_refused` | The spec asks for a live mode |
| `policy_spec_invalid` | A field is missing, unknown or out of range |
| `policy_spec_digest_mismatch` | The spec is not the pinned one |
| `future_dated_input` | Something was known only after the cutoff or the period |
| `mixed_forecast_periods`, `mixed_forecast_targets` | Rows of more than one as-of time or target |
| `forecast_input_invalid` | A malformed row, crossing quantiles, an out-of-range return, an outcome known too soon, uneven coverage or a bad tape option |
| `forecast_package_absent` | A forecast file was given, but `tessera-trading-forecast` is not installed |
| `return_source_unavailable`, `uncertainty_missing` | The forecast lacks what the spec needs |
| `risk_model_invalid` | A risk model or covariance is not finite, square, symmetric or positive semidefinite, a specific variance is not positive, or its parts cover different names |
| `schedule_invalid` | A trade to schedule has a side other than buy or sell, a weight that is not positive and finite, or a negative or non-finite dollar volume |
| `limits_outside_guard` | A plan limit is looser than the risk guard's |
| `trading_module_disabled` | The Trading module is not enabled on the instance |

## Limits of the method

- The lookahead is approximate: weights do not drift inside it, and only period 1 is traded.
- One factor misses sector and style risk. Use sector limits for the first.
- Bands and the turnover limit act after the solver, so the final plan can differ from its optimum.
- `as_of` is compared with the period by date. The caller must make sure that the inputs were known
  before the price the period trades at.
- Costs are a flat rate per side. There is no market impact in the objective.
- The do-nothing book buys dollar-volume weights once and has no limits, so it may be more invested.
