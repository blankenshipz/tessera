# tessera-trading-marketstate

Point-in-time market state and regime-overlap diagnostics for the **Trading** platform of Tessera.
It is a separate distribution; a `tessera-control` install never includes it. It is a pure library
in plain Python: it ships no data, adds no command, route or tool, and places no orders. Its numbers
are diagnostics, never a gate verdict.

| Module | What it does |
|---|---|
| `state` | The market state at a decision time, with the reason for every value that is missing |
| `overlap` | How much a recent window of states overlaps the history before it |

It needs `tessera-trading-panel`, `tessera-trading-historicaldata` (a panel's returns) and
`tessera-trading-shiftbench` (the overlap arithmetic), which itself needs `tessera-control`.

## Example

```python
from tessera_trading_marketstate import OverlapRule, build_states, compare_windows

states = build_states(panel, fred_rows)  # one state per session, each at its own decision time
report = compare_windows(states, OverlapRule(recent_window=20, recency_decay=0.99))
report.auc, report.ess_share, report.k_hat, report.excluded_sessions
```

The two rule values only show the shape; they are not recommendations and have no default.

## Inputs

- **Returns**: a `tessera_trading_panel.Panel`, or a `ReturnTable` of dated returns that were
  computed elsewhere, with a `known_at` on each. A table may also hold the market's own return.
  Each return is dated its session's day at 00:00 UTC; another time is refused
  (`return_time_invalid`), and so is a second row for one name and day that is not a revision of the
  first (`return_ambiguous`). A known return on a day that is not in the table's calendar, but lies
  between sessions of the window, is not used and is counted as `session_unknown` in
  `skipped_returns`; days outside the window are ignored.
- **Macro series**: dated rows in the shape of `tessera-connector-fred` (entity `fred:<SERIES>`,
  field `value`), as `PitRow`s, mappings or core's dated rows.

## Features

| Feature | Definition |
|---|---|
| `market_volatility_20`, `market_volatility_60` | standard deviation of the daily market return over 20 and 60 sessions, not annualised |
| `return_dispersion` | standard deviation across names of the latest session's returns |
| `average_correlation_60` | exact mean pairwise correlation over 60 sessions |
| `market_return_60` | the daily market return compounded over 60 sessions |
| `momentum_return_60` | mean of each name's own compounded 60-session return |
| `treasury_10y`, `treasury_2y` | latest yields (`fred:DGS10`, `fred:DGS2`), in percent |
| `treasury_slope_10y_2y` | 10-year minus 2-year yield |
| `vix_level`, `vix_slope` | VIX (`fred:VIXCLS`), and 3-month VIX (`fred:VXVCLS`) minus VIX |
| `credit_spread` | Baa corporate yield minus the 10-year Treasury (`fred:BAA10Y`) |

`StateConfig` chooses the features, the series behind them, the oldest age allowed for each series
(10 days by default) and the fewest names in a cross-section. Some FRED series are copyrighted by
their source: check a series' notes before you use it.

## Choices to know about

- **The market is what you pass in.** Without a market series, the market return is the
  equal-weight mean over every name with a return that session. Nothing picks a universe for you.
- **Momentum and correlation cover names that traded on all 60 sessions.** Names that were listed,
  halted or delisted inside the window are not in those two; they are in the daily market return.
  A name whose return never changes has no correlation, so it does not count towards `min_names`
  there.
- **Returns that are not one-session total returns are left out** and counted in
  `skipped_returns`: those that span a halt, are refused, or whose split and dividend rows are not
  settled. Under the `strict_settled` replay policy that is every recent return, so the market
  features are then missing.
- **The latest known release counts.** A revision applies from its own `known_at` on.
- **Reasons do not disclose the future.** A series that is published later is `absent` until then.
- **Age counts from the day a number is for**, so it includes the publication lag, weekends and
  holidays.
- **A slope uses one day for both series**, the latest that has both. When each series is fresh but
  that shared day is too old, the slope is `common_day_stale` and neither series is listed in
  `missing_series`.
- **A supplied market series that lacks the latest session** gives `not_yet_known`, or `absent` when
  none of its returns is known.
- **Normalising is a separate step.** `normalise_states` scales each state by the states before
  it, over all of them or a trailing window. It never uses the state itself or a later one.
- **Cost.** Each state is built from its own as-of view of all the rows, whether the source is a
  panel or a `ReturnTable`, so building every session of a long history of many names is slow.
  Build a contiguous recent range of sessions instead: `compare_windows` needs consecutive ones.
- **A partly published session.** A session counts once it has `min_names` returns. If only some
  names have reported for the latest session, the market features describe those names only, and
  the state's `names` shows how many there were.

Reasons for a missing value: `absent`, `stale`, `no_common_day`, `common_day_stale`,
`not_yet_known`, `insufficient_history`, `gap`, `too_few_names`, and `constant` for a normalised
value.

## Overlap

`compare_windows` compares the last `recent_window` states with those before them. It calls
`similarity_scores` and `choose_weighting` of `tessera-trading-shiftbench`, so `auc`, `ess_share`,
`k_hat` and the weights are identical to the benchmark's on the same states. `similarity_ess_share`
and `similarity_k_hat` are computed again with the benchmark's own functions, because it does not
report them when its skip rule applies.

- **Mixed states are refused.** All compared states must have one definition: the same
  configuration, kind of returns and market series, and all raw or all normalised by the same rule
  (`config_mismatch`). They must also have one data label (`label_mismatch`), so that made-up and
  real data are never compared unnoticed; a missing label does not match a given one. The report has
  both as `definition_digest` and `data_label`. The kind of returns is `returns_definition` on a
  state: `panel:<replay_policy>` or `table:<field>`. `normalise_states` refuses the same mixes.
- **Give it consecutive sessions.** `compare_windows` expects one state for every session, with none
  left out. It has no calendar, so it cannot tell that a session was never built: such a session is
  not in `excluded_sessions` or anywhere else in the report, and the windows, gaps and weekly blocks
  then span more time than their counts say. This matters when you pass `sessions` to
  `build_states`.
- **Skip rule and trust checks.** `skip_rule` is true when the AUC is too low for weighting to be
  worthwhile: the weights are then uniform, `ess_share` is 1 and `k_hat` is empty. `fallback` is
  true when the effective sample is too small (`ess_too_low`) or the tail too heavy
  (`k_hat_too_high`): the weights and `ess_share` are then those of recency weighting.
  `similarity_ess_share` and `similarity_k_hat` always describe the similarity weights. The
  thresholds applied are in the report.
- **Purge gap.** Three sessions between the windows are not learned from. The weights leave out the
  last two sessions, whose labels are not known yet.
- **Missing values.** A feature that no compared session has is dropped (`dropped_features`). A
  session that lacks any other feature is excluded (`excluded_sessions`). A feature that only a few
  sessions have therefore excludes the rest: name the features to use in `OverlapRule` instead.
- **Excluded sessions close up.** A weekly block is five usable sessions, and the gaps cover at
  least as many sessions as before.
- **Which sessions were used.** `session` is the one you asked for. If the last sessions are
  excluded, the numbers describe an earlier end: `last_used_session`. `last_weighted_session`,
  `reference_bounds` and `recent_bounds` give the other dates.
- **Too little left is refused** (`overlap_history_short`): fewer than five usable sessions of
  history, or fewer usable recent ones than `min_recent_sessions` (half the window by default).
- **Raw or normalised states** both work, but not together. The classifier scales its inputs over the two windows.
- **The AUC is in-sample.** With many features and a short window it is above 0.5 even when nothing
  changed.

Every record is a frozen dataclass with `to_json()`, and the same input gives the same canonical
bytes. An infinite `k_hat` is written as `"inf"`. Refusals are `MarketStateRefused` with a `code`; a
peer package's refusal keeps its own code. Settings of the wrong type are
`parameter_invalid`. Numbers too large to compute with are `value_invalid`.

## Tests

```sh
python -m pytest packages/tessera-trading-marketstate/tests
```

The repository's default test run includes the same tests through
`tests/test_trading_marketstate_*.py`. A new test module here needs one there too.
