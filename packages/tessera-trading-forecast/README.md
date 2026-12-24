# tessera-trading-forecast

Forecast records and the checks around them, for the **Trading** platform of Tessera. It is a
separate distribution: a `tessera-control` install never includes, imports or runs it, and its
commands refuse (`trading_module_disabled`) unless the Trading research module is enabled. It needs
the standard library and `tessera_stats` only, and ships no data and no result.

| Module | Content |
|---|---|
| `records` | the frozen `tessera-trading-forecast-v1` file: seven columns, a 23-level quantile grid, canonical bytes, sha256 fingerprint |
| `baselines` | 20 price features, a stdlib ridge, random ranking, momentum, trivial rules, long-run average and HAR variance |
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

Limits: conformal recalibration gives long-run average coverage, not per-stock or crisis coverage.
Beyond the 0.01 and 0.99 quantiles a surprise rests on a fitted exponential tail and is marked
`extrapolated`. Passing the lookahead guards does not prove there is no leak.

    tessera trading forecast --state-dir DIR validate FILE
    tessera trading forecast --state-dir DIR fingerprint FILE
    tessera trading forecast --state-dir DIR surprise FILE --fingerprint SHA256 \
      --recorded-at 2026-01-05T21:30:00Z --outcomes outcomes.jsonl

`outcomes.jsonl` has one object per line with `as_of`, `instrument`, `target`, `horizon`, `value`,
`known_at` and, optionally, `window_opens_at`. The stage that writes baseline forecasts is `workloads/trading-baseline`.
