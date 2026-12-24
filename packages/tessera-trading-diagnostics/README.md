# tessera-trading-diagnostics

Timing diagnostics (R3) and a persistence-aware objective (R4) for the **Trading** platform of
Tessera. It is a separate distribution, uses synthetic data only and places no orders. A diagnostic
is never a gate number.

**Implemented:** the pre-registration, the timing metrics with their floors, the metrics'
validation, the objective, its smoothing control with the cut rules, and the commands for both
studies. **Not built:** a real-data stage. It needs its own locked plan.

| Module | Content |
|---|---|
| `prereg` | the `tessera-trading-diagnostics-prereg-v1` file: strict validation, canonical digest, pinned form |
| `timing_ic` | IC by lead and stale-score IC, beside a random ranking |
| `timing_book` | capture ratio and response latency, beside the do-nothing book |
| `timing_validation` | keeps a metric only if it ranks a known-better book above the same book run late, in the pre-registered share of cells; exports the survivors and records the dropped |
| `persistence` | the plain, blended and (only if named) change-penalized ridge, with their IC, φ, turnover and break-even IC |
| `smoothing_control` | the plain scores smoothed and matched on turnover, and the cut rules: `cut` or `survives`, a synthetic study result only |
| `cli` | `tessera trading diagnostics prereg`, `timing` and `persistence` |

## Commands

```sh
tessera trading diagnostics prereg FILE [--expected-digest SHA256]
tessera trading diagnostics timing --prereg FILE --expected-digest SHA256 \
    --cost-bps BPS --floor-seeds SEED... [--out NEW_FILE]
tessera trading diagnostics persistence --prereg FILE --expected-digest SHA256 \
    --cost-bps BPS --train-sessions N --ridge-penalty X [--out NEW_FILE]
```

Run `prereg` first and record its digest: a study refuses any other file. The options above are not
in the pre-registration, so its digest does not cover them. They have no defaults, and the output
records each one, so state them before the run as well. `--floor-seeds` needs at least 20 different
seeds. The book is the card's, from `tessera_trading_book`, with no extra limits.

- `timing` prints the validation `report`, every cell's metrics beside their `floors` (random
  rankings, the do-nothing book), and the `survivors` that a plan can name under
  `scoring.diagnostics`.
- `persistence` prints the `report`: the plain, smoothed and learned arms of every cell, and
  `study_results`, which is `cut` or `survives` for each learned objective. That is the result of a
  synthetic study and not a platform verdict.

The output is deterministic JSON labelled `"evidence": "synthetic"` and `"diagnostic_only": true`.
No command writes instance state, changes a verdict or selects a horizon.

## Pre-registration

Every field of the pre-registration is required and none has a default. The example shows the
shape; its values are not recommendations.

```json
{
  "format": "tessera-trading-diagnostics-prereg-v1",
  "evidence": "synthetic",
  "sessions": 120,
  "names": 24,
  "panel_ic": 0.05,
  "half_lives": [2, 5, 20],
  "phis": [0.5, 0.9],
  "seeds": [1, 2, 3],
  "keep_share_of_cells": 0.8,
  "ic_leads": [1, 2, 5],
  "capture_ratio_proxy": null,
  "response_latency_proxy": null,
  "weight_1": 0.5,
  "weight_5": 0.5,
  "change_penalty": null,
  "smoothing_factors": [0.2, 0.5, 1.0],
  "turnover_match_tolerance": 0.05
}
```

- The cells are every half-life with every phi and every seed. A pair the synthetic panel cannot
  plant is refused, not skipped. Every list is strictly increasing.
- A proxy is `null` or `{"name", "definition"}`. With `null` its metric stays `synthetic_only`.
- `change_penalty` is `null` or `{"name", "strength"}`. With `null` that variant does not run.
- Both blend weights are above 0 and they sum to 1.

Refusal codes: `prereg_field_missing`, `prereg_field_unknown`, `prereg_invalid`,
`prereg_digest_mismatch`, `prereg_exists`. The studies add, among others, `cost_invalid`,
`floor_seeds_invalid`, `setup_invalid`, `out_exists` and `out_invalid`. A digest shows that the content did not change; when it
was recorded is only as sure as the place it was recorded in.
