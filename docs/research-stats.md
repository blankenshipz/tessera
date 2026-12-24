# Research statistics (`tessera_stats`)

`tessera_stats` is a stdlib-only library of generic research maths. It does
not talk to campaigns, ledgers, modules or the control plane, and it ships
no strategy values, features or empirical results. Anyone running a
bounded experiment can use it, in any domain.

The formulas are the published ones; each module docstring cites the paper
it implements. This page is a short map of the public API.

## Planned group-sequential tests

`group_sequential_design` computes Pocock (1977) or O'Brien–Fleming (1979)
boundaries for a pre-declared number of looks, by the recursive integration
of Armitage, McPherson and Rowe (1969). The default is a one-sided Pocock
plan, whose two-look 5% threshold is about z = 1.88.

`power` and `minimum_detectable_effect` evaluate that plan under a constant
per-observation effect (mean divided by a pre-fixed scale). A one-look 5%
test of 250 unit-variance observations, at 80% power, has an MDE of about
0.16, which is `(z_{α} + z_{power}) / √n`.

`evaluate_planned_test` applies the plan to a series. Daily values may be
clipped at four times a pre-fixed scale so one extreme observation cannot
decide the result, and the standard error can be a Newey–West estimator so
serial correlation is not ignored. This is the test that is allowed to
promote. Look sizes are an input (for example 250 then 500); the library
does not hard-code a study length.

## Stop monitor, display band and rollback detector

`StopMonitor` (and `evaluate_stop_monitor`) keep an e-process — a
non-negative test martingale — for the hypothesis that the mean of a
clipped series is at most zero (Waudby-Smith and Ramdas 2024; Ramdas,
Grünwald, Vovk and Shafer 2023). Ville's inequality says the chance the
evidence ever reaches `1/α` (20 at 5%) is at most `α`, without assuming
that observations are independent or identically distributed. The monitor
can **stop**. It must **never be used to promote**.

`always_valid_mean_band` is a Robbins / Howard–Ramdas normal-mixture
confidence sequence for the running mean. It is a display of progress and
decides nothing.

`CusumDetector` is Page's (1954) CUSUM. `calibrate_cusum_threshold` sets
the alarm level from replay (or any other collection of null seasons) so
that at most a target fraction of those same seasons alarms. It refuses
to return a threshold that misses the target; see
[Input refusals](#input-refusals).

`diebold_mariano` is the paired Diebold–Mariano (1995) test of forecast
loss, with the Harvey–Leybourne–Newbold (1997) small-sample correction on
by default.

## Probabilistic scorecard

Scores are computed unweighted over the supplied sample, whatever weights
were used in training.

- `crps_gaussian`, `crps_ensemble` and `crps_from_quantiles` implement the
  continuous ranked probability score (Gneiting and Raftery 2007). In one
  dimension the `energy_score` equals CRPS; in several dimensions it is
  the same authors' energy score.
- `twcrps_ensemble` is the threshold-weighted CRPS of Gneiting and Ranjan
  (2011), via a chaining function. Built-in weights emphasise the region
  above, below, or in both tails of a threshold. `twcrps_from_quantiles` is
  the same score for a quantile forecast.
- `variogram_score` is the Scheuerer and Hamill (2015) score of order `p`
  (0.5 by default) for a joint ensemble. It tests the dependence between
  coordinates and does not see a shift common to all of them, so use it
  beside a marginal score. Pair weights are optional; only the sum of the two
  weights of a pair matters.
- `random_portfolio_variogram_score` averages that score over random pairs of
  long-only portfolios. The seed is required, and the same seed gives every
  forecast the same portfolios.
- `weighted_interval_score` is the Bracher, Ray, Gneiting and Reich (2021)
  quantile form, a discrete CRPS.
- `qlike` and `mean_qlike` are Patton's (2011) proper score for a variance
  forecast, `log(h) + y/h`. `mean_from_quantiles` approximates the mean of a
  quantile forecast, and understates it when the right tail is long.
- `ScorecardReferences` records a pre-fixed no-skill score and a strong
  simple baseline score, and reports skill against each.

`pit_gaussian`, `pit_from_ensemble` and `pit_histogram` build a probability
integral transform histogram (Rosenblatt 1952; Diebold, Gunther and Tay
1998). A U-shape means the forecasts are too narrow; a hump means they are
too wide. `tail_surprise` is `-log(2 min(PIT, 1-PIT))`.

`reliability_diagram` is a binned predicted-versus-realized plot with an
expected calibration error. `interval_coverage` and `quantile_coverage`
report the empirical coverage of predicted intervals and quantile bands.

## Deflated Sharpe and error budgets

`probabilistic_sharpe_ratio` and `deflated_sharpe_ratio` follow Bailey and
López de Prado (2012, 2014). The deflated ratio is a PSR whose benchmark is
the expected maximum Sharpe over `n_trials` independent null attempts. Pass
the attempt count in from a ledger or any other record; this library does
not keep one.

`ErrorBudget.allocate` splits a programme-wide false-promotion chance
across a pre-declared maximum number of confirmatory tests. The
`front_loaded` scheme uses relative weights `(4, 2, 1, …, 1)`, so a 10%
budget over six tests is 4%, 2%, then 1% each. Equal slices are the
Bonferroni split. Fixed slices are a union bound, so they remain valid
whatever the dependence between tests. `bonferroni_alpha` and
`sidak_alpha` are also available; the Šidák figure assumes independence.

## Success rates and Pareto ranking

`wilson_interval` and `clopper_pearson_interval` are for independent trials.
`cluster_bootstrap_interval` and `clustered_wilson_interval` are for trials
that share a cluster, and `cluster_counts` groups raw outcomes for them.
`paired_success_difference` compares two candidates on the same trials.

`rank_candidates` drops candidates that break a `ConstraintSpec`, then sorts
the rest into Pareto fronts, with crowding distances. `dominates`,
`constraint_violations`, `non_dominated_sort` and `crowding_distances` are
its parts. `hypervolume` is exact up to three objectives and a seeded Monte
Carlo estimate above that. Ranks treat the values as exact.

[Multi-objective scoring](multi-objective-scoring.md) uses these functions
to score candidates against a locked set of objectives.

## Input refusals

These functions raise `ValueError` rather than return a result that looks
valid but is not. Series, quantiles and parameters must be finite.

- `CusumDetector`, `season_max_statistic` and `calibrate_cusum_threshold`
  refuse a non-finite `target`, a negative or non-finite `allowance`, and a
  `scale` that is not positive and finite. A NaN in any of them would hold
  the statistic at zero, so the detector could never alarm. A statistic
  that overflows is refused for the same reason.
- `calibrate_cusum_threshold` refuses a `target_far` that the null seasons
  cannot meet. The threshold is one of the observed season maxima, so at
  least one season always alarms and the lowest possible rate over `n`
  seasons is `1/n`. The minimum season count is therefore the smallest `n`
  with `1/n ≤ target_far`: 20 seasons at 5%, 100 at 1%. The error names it.
  Enough seasons can still be refused when too many tie at the largest
  maximum, for example when every maximum is 0. The rate is measured on the
  supplied seasons and does not bound the rate in future ones.
- `evaluate_planned_test` refuses `scale` when `use_hac` is true (the
  default) and `hac_lags` when it is false, because the argument would be
  ignored. A supplied `scale` must be positive and finite. A look of size 1
  is refused unless `use_hac` is false and a `scale` is given.
- `diebold_mariano` refuses a `horizon` that is not smaller than the number
  of paired observations.
- `crps_from_quantiles` and `quantile_coverage` refuse crossing quantiles:
  values that decrease as the level rises. Equal neighbours are allowed.
- `weighted_interval_score` refuses a repeated `alpha`, and intervals that
  are not nested: one with a smaller `alpha` must contain every interval
  with a larger one. Shared endpoints are allowed.
- `twcrps_ensemble` refuses a non-finite `threshold` for the `above`,
  `below` and `tails` weights, and a negative one for `tails`.
- `variogram_score` refuses a `p` that is not positive and finite, members
  whose length differs from the observation, and weights that are negative,
  non-finite or not a square matrix of that dimension.
  `random_portfolio_variogram_score` also refuses fewer than two coordinates
  and a negative or non-integer `seed`.

## What this package does not do

It does not load data, call a vendor, store attempts, bind a result to a
gate card, or decide a promotion. Those belong in other Tessera components
that can *use* these functions. It has no optional numerical dependencies.
