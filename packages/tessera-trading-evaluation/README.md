# tessera-trading-evaluation

Honest-evaluation views and factor controls for the Tessera Trading module (Trading platform
only). Standard library only, except for the optional `probabilistic` module; deterministic and
descriptive: no output is a pass, a fail or a gate verdict, and nothing here places an order or
moves money.

| Module | What it produces |
|---|---|
| `views` | Value-weighted, top 500, net of 10 bps; then equal-weighted; then without the least liquid third. The order is fixed. |
| `costs` | Net return at 5, 10 and 20 bps one-way, break-even cost, and a liquidity-scaled spread proxy. In every view as `cost_sensitivity`. |
| `factors` | Trailing-only market, sector, size, momentum, reversal and volatility-timed momentum returns. |
| `controls` | Alpha and betas with Newey-West errors. A control that cannot be built is `control_unavailable`. |
| `cohorts` | Top-to-bottom tenth return gap, worst drawdown, IC stability. |
| `relative_skill` | Pairwise skill on the dates and instruments both contestants scored; scores on traded names. |
| `probabilistic` | Forecast files scored against matured outcomes, beside both fixed references (needs the `probabilistic` extra). |
| `report` | The record, its canonical bytes and sha256, with one evidence class. |

Each module's docstring gives its input fields and exact definitions.

```
tessera trading evaluation views|controls|cohorts|relative-skill|record --input FILE
```

The command refuses with `trading_module_disabled` (exit 2) unless the trading module is enabled
on the instance named by `--state-dir`.

Two things to get right in the input:

- `forward_return` must cover one rebalance period, so consecutive returns do not overlap.
- The controls match a strategy return to factor returns by the session it was *earned* in. Give
  the views a `return_date`, or date the strategy series that way yourself.

## Probabilistic scorecard

`probabilistic_scorecard` scores a candidate's `tessera-trading-forecast-v1` files and those of the
two references fixed for each target family: `random_ranking` and `lightgbm` for `rank` and
`return`, `long_run_average` and `har` for `variance` and `volatility`. It is a Python function; the
command line has no verb for it. It needs `tessera-control` (which ships `tessera_stats`) and
`tessera-trading-forecast`, declared as the `probabilistic` extra. The extra sets no minimum version:
`tessera-control` must be recent enough that `tessera_stats` has `variogram_score`.

Without these, only this function and `CoMovement` are unavailable. Reading either as an attribute of
the package refuses with the code `forecast_package_absent`, `hasattr` is false, and
`from tessera_trading_evaluation import probabilistic_scorecard` raises Python's plain
`ImportError`, with no hint of the cause. To find it, access
`tessera_trading_evaluation.probabilistic_scorecard` for the coded refusal, or run
`import tessera_trading_evaluation.probabilistic`, whose error names the missing peer. A star import
never includes the two names.

```python
from tessera_trading_evaluation import CoMovement, probabilistic_scorecard, seal
from tessera_trading_forecast.surprise import Outcome

record = probabilistic_scorecard(
    candidate_files,  # ForecastFile objects of one producer
    reference_files,  # those of both references
    outcomes,  # Outcome objects; known_at is the maturity time
    scored_at="2026-01-31T00:00:00Z",
    families={"residual_return": "return"},
    size_groups={"2026-01-05T21:00:00Z": {"sm_a": "large", "sm_b": "small"}},
    tail_thresholds={("residual_return", 1): 0.03},
    evidence_class="replay",
    co_movement=CoMovement(joint_targets=("residual_return",), seed=1),  # optional
)
sealed = seal(record)  # the record and the sha256 of its canonical bytes
```

There is one cell per target, horizon and size group, plus the group `all`.

| Part of a cell | Definition |
|---|---|
| `crps` | From the 23 quantiles or the samples. |
| `tail_crps` | CRPS counted only where the absolute value is at least the threshold you give for that target and horizon. Fix it before you see the outcomes. |
| `qlike`, `normalized_qlike` | Variance and volatility targets only, on the mean of the forecast variance. Volatilities are squared first. |
| `co_movement` | Variogram score per ordered pair of instruments, and over seeded random portfolios. |
| `pit` | Histogram, shape and chi-square for each producer. |
| `interval_coverage` | Nominal and empirical coverage, misses below and above, and mean width of the eleven central bands. |

Each score is lower-is-better and is reported for the candidate and both references, with the
difference from each and the skill `1 - score / reference`. A skill is null when the reference
scores 0, and plain `qlike` has none because it can be negative. The skill is also null when the
reference is perfect except for rounding error on every unit of the cell, or every `as_of` for
`co_movement`; its score and difference are reported as computed. Each unit is judged at its own
scale, so one very large unit does not hide a real error on a small one. For `crps` and `tail_crps`
the limit is 64 machine epsilons times the largest absolute value among the unit's outcome and the
reference's forecast values. For `co_movement` the same allowance applies to the values before they
are raised to the power `p`, for each pair of instruments or portfolios, so it also holds for a small
`p` and tied outcomes. A mean, difference or skill too large for a float refuses the scorecard
(`score_undefined`), naming the cell and metric.

Each cell also gives `sample_members`, the fewest and most samples per unit for each producer scored
from samples, and `same_sample_count`: false when those producers differ on any unit, null when
fewer than two are scored from samples. A scored `co_movement` has its own pair of these fields.

The record identifies its inputs. `forecasts` lists the fingerprint of every file. `scored_on` gives
the number of outcomes scored, a sha256 over them (value, `known_at` and `window_opens_at`) and a
sha256 over their size groups. Unmatured outcomes are in neither digest. `parameters` holds the
family of every forecast target and every tail threshold, sorted by target and horizon, even when
nothing has matured and there are no cells; each cell's `tail_crps` repeats its threshold. In
`coverage_of_units`, `outcomes_without_distribution` counts the outcomes, matured or not, with no
quantile or sample forecast, including those that have only a rank score.

What it will not do:

- **Score an outcome early.** An outcome with `known_at` after `scored_at` is counted in
  `excluded_unmatured`. One known at or before its forecast's `as_of` is refused
  (`outcome_not_after_forecast`), and so is a forecast from after `scored_at`
  (`forecast_after_evaluation`).
- **Compare different samples.** All three producers must forecast the same units
  (`forecast_units_differ`), each with quantiles or samples (`no_distribution`). Rank scores alone
  are counted, not scored. The files `workloads/trading-baseline` writes for `random_ranking` hold
  rank scores only, so that reference needs a distribution before it can be used here.
- **Ignore a tail threshold.** An entry for a target and horizon that no file forecasts is refused
  (`tail_threshold_unexpected`).
- **Assume that samples are joint.** Co-movement is computed only for targets you list in
  `joint_targets`, where sample `k` of every instrument is one scenario for all three producers.

Limits:

- It does not prove that a forecast was written before its outcome; check the recorded fingerprint
  with `check_precommitment` from `tessera-trading-forecast`.
- The PIT chi-square is not a p-value: units on one day, and overlapping horizons, are dependent.
- A producer with fewer samples is at a disadvantage. The sample scores are not corrected for
  ensemble size: with `m` independent samples, the expected CRPS is higher than that of the
  underlying distribution by the mean distance between two samples divided by `2m`. The tail CRPS and
  the variogram scores have a similar penalty, also proportional to `1/m`. When `same_sample_count`
  is false, part of a difference may be due to this alone.
- One realized variance or volatility of zero or less refuses the whole scorecard
  (`realized_variance_invalid`), because QLIKE is not defined there. Decide how to treat such
  outcomes, for example a day without trades, before you call it.
- Few samples distort the diagnostics. With `m` samples the PIT takes only `m + 1` values, so its
  histogram can be uneven for a calibrated forecast unless `m + 1` is a multiple of `pit_bins`, and
  wide bands cover too little.
- The mean of a quantile forecast puts the mass beyond the outermost levels on those levels, which
  understates a long right tail in QLIKE.
- When the producers share no output type, `same_output_type` is false and small CRPS differences
  are not meaningful.
- The random portfolios restart from the same seed at each `as_of`, so dates with the same number of
  instruments use identical weights by position. All three producers get the same portfolios, so the
  comparison between them stays fair.
- The full variogram score grows with the square of the number of instruments. Use
  `pairwise=False` for a broad universe.
