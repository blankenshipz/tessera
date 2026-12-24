# tessera-trading-forecast

Forecast records and the checks around them, for the **Trading** platform of Tessera. It is a
separate distribution: a `tessera-control` install never includes, imports or runs it, and its
commands refuse (`trading_module_disabled`) unless the Trading research module is enabled. It needs
the standard library and `tessera_stats` only, and ships no data and no result.

| Module | Content |
|---|---|
| `records` | the frozen `tessera-trading-forecast-v1` file: seven columns, a 23-level quantile grid, canonical bytes, sha256 fingerprint |
| `baselines` | 20 price features, a stdlib ridge, random ranking, momentum, trivial rules, long-run average and HAR variance |
| `risk_heads` | the volatility head: a dated HAR realized-variance forecast per name and horizon |
| `conformal_live` | adaptive forecast ranges from matured outcomes only, with a demotion flag |
| `surprise` | PIT and surprise per stock-day against a forecast fingerprinted before the outcome was known |
| `scorecard_refs` | the no-skill reference and strong simple baseline of each target, by horizon and size group |
| `lookahead` | six guards against text and lifecycle leakage |
| `cli` | `tessera trading forecast validate`, `fingerprint`, `surprise` |

Rules the code enforces:

- **A forecaster does not decide.** A field, target or producer name that speaks of an action,
  position, weight, order, trade or P&L is refused (`action_field_refused`).
- **Direct horizons.** One output per horizon, and no rollout field (`rollout_field_refused`).
- **Pre-commitment.** Surprise is refused unless the file's own fingerprint was recorded strictly
  before the outcome's `known_at`, and the outcome names the forecast's own `as_of`. The recorded
  time is only as honest as the ledger it came from.
- **Label window.** A record made at or after an outcome's `window_opens_at` is refused. The field
  is optional: without it, a forecast recorded while its label window was already running is not
  detected. `--max-recording-delay-seconds` (`max_recording_delay_seconds` from Python) bounds the
  delay after `as_of` as well.
- **Unweighted scores.** No function takes or returns an outcome or sample weight.

## Volatility head

`har_forecasts` regresses the mean realized variance of the next `h` sessions on the last session's
variance and its 5- and 22-session means (Corsi 2009). Each name and horizon (1, 5 and 22 by
default) has its own direct fit.

    from tessera_trading_forecast import RealizedVariance, har_forecasts
    report = har_forecasts(observations, as_of=as_of, sessions=calendar, instruments=names)
    report.variances(5)      # {instrument: mean variance over the next five sessions}
    report.unavailable       # names without a forecast: reason, detail and counts

- A `RealizedVariance` is used only when its `known_at` is at or before `as_of`, as a term and as
  part of a training target. `known_at` defaults to the session's own time; state it when the value
  arrives later.
- Nothing is filled in. A session without a value is a gap: training rows that touch it are
  skipped and counted, and a name whose latest 22 sessions touch one has no forecast. A fit needs 30
  complete training rows.
- A forecast is never below the floor, by default the smallest positive training variance, and
  `floor_applied` says when it was used.
- `extrapolated` marks a forecast whose latest daily, weekly or monthly term is outside the range
  that term had in training.
- `report.last_session` is the calendar session the forecasts start from, and
  `report.days_since_last_session` its age at `as_of`. An out-of-date calendar is not refused, so
  check the age: more than a weekend or holiday explains means the forecasts are stale.
- A name whose variances are too extreme to compute with (around 1e160) is listed as unavailable
  with the reason `numeric_failure`; the other names are unaffected.
- Each forecast carries its terms, coefficients, penalty, training dates and row counts.

Limits: a linear regression on past variance reacts to a jump after the fact and knows nothing of
scheduled events. It gives a point forecast, with no range around it.

## Adaptive ranges

`calibrate_ranges` replays the forecasts and outcomes of one target and horizon, and issues the
ranges for the forecasts made at `as_of`. After each step, the outcomes of one forecast time that
became known together, the miss level moves by `gamma * (alpha - miss fraction)`. The range is read
off each name's own quantile grid at that level.

    from tessera_trading_forecast import calibrate_ranges, range_forecasts
    history = [row for file in files for row in range_forecasts(file, "residual_return", 5)]
    result = calibrate_ranges(history, outcomes, as_of=as_of, alpha=0.1, gamma=0.01)
    result.ranges, result.effective_level, result.demotion

- Only outcomes with `known_at` at or before `as_of` count, each once, and each is judged on the
  range issued at the time. Later ones are counted in `immature_excluded`; forecasts still without
  an outcome are listed in `pending`.
- With no matured outcome the forecast's own range is issued unchanged.
- `ranges` covers only forecasts made at exactly `as_of`. It is empty when there are none, for
  example when `as_of` is later than the latest forecast; the level and the flag are still given.
- The level is not clipped. At 0 or below the range is unbounded, at 1 or above it is empty, and
  `kind` says so.
- `demotion` is flagged when the last 4 cross-sections each had at least half their names outside,
  or when the mean miss fraction of the last 60 is more than 0.1 above the target, judged from 40
  on. `DemotionRule` sets the thresholds.
- A cross-section is every matured name of one forecast time, pooled even if the outcomes arrived at
  different times. Each counts equally in the mean. One that has partly matured is judged on the
  names known so far, so the flag can change as the rest arrive.
- The flag clears when the condition ends, and `last_flagged_at` keeps the time. It only reports:
  nothing in this package acts on it.
- A miss is defined as in `surprise.recalibrate`, except for an outcome exactly on several equal
  quantiles: it is inside a range that ends there, but `recalibrate` can count it as a miss.

Limits: the guarantee is average coverage over many steps, not for one stock, one day or a crisis.
Coverage falls first and recovers after a shift, more slowly at longer horizons, whose outcomes
arrive late. Wide ranges can hide a poor forecast, so read `effective_level` and
`nominal_miss_rate` too.

## Other limits

Conformal recalibration gives long-run average coverage, not per-stock or crisis coverage.
Beyond the 0.01 and 0.99 quantiles a surprise or an adaptive range rests on a fitted exponential
tail and is marked `extrapolated`. Passing the lookahead guards does not prove there is no leak.

## Commands

    tessera trading forecast --state-dir DIR validate FILE
    tessera trading forecast --state-dir DIR fingerprint FILE
    tessera trading forecast --state-dir DIR surprise FILE --fingerprint SHA256 \
      --recorded-at 2026-01-05T21:30:00Z --outcomes outcomes.jsonl

`outcomes.jsonl` has one object per line with `as_of`, `instrument`, `target`, `horizon`, `value`,
`known_at` and, optionally, `window_opens_at`. The stage that writes baseline forecasts is `workloads/trading-baseline`.
