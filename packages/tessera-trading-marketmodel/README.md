# tessera-trading-marketmodel

The specification, input alignment and data gate of a small transformer that scores stocks one and
five sessions ahead. It is a **skeleton for synthetic data only**. It has not been trained on market
data, makes no claim of skill, and places no orders.

This package is a pure library: the standard library and the panel, parity and forecast packages,
never PyTorch. The model itself is in
[workloads/trading-marketmodel](https://github.com/blankenshipz/tessera/blob/main/workloads/trading-marketmodel/README.md).
It adds no command, route or agent tool.

## The model's shape

`MarketModelSpec` describes a transformer over a grid of sessions by stocks. In each layer a stock
first attends to its own past, then to the other stocks of the same session, then passes through a
feed-forward block.

| Field | Default | Meaning |
|---|---|---|
| `d_model`, `n_heads`, `n_layers`, `ffn_dim` | 128, 8, 4, 448 | Width, heads, layers, feed-forward width |
| `context_sessions` | 60 | How many sessions each date attention reads, today included |
| `input_dim` | 7 | One per panel token; no other value is accepted |
| `dropout` | 0.0 | Used in training only |
| `horizons` | (1, 5) | One direct output each; no other value is accepted |

The context is per layer. A score can therefore depend on up to `n_layers * (context_sessions - 1)`
earlier sessions, each layer reaching back from the one above it.

`parameter_count()` gives the exact number of parameters, 995,970 for the defaults, and
`parameter_breakdown()` splits it by part. The PyTorch model refuses to be built with any other
count. `spec_digest(spec)` is the sha256 of the canonical JSON.

There is no rollout: a five-session score is its own output, not five one-session steps. A setting
that asks for one is refused (`rollout_refused`), as is any other horizon (`horizon_unsupported`).

## Inputs

```python
from tessera_trading_marketmodel import MarketModelSpec, token_batch, training_batch
from tessera_trading_panel import SynthSpec, planted_final_returns, synthesize

panel = synthesize(SynthSpec(seed=24, sessions=80, names=14))
tokens = token_batch(panel)  # values[session][stock][token] and mask[session][stock]
tokens, targets = training_batch(panel, final_returns=planted_final_returns(panel))
MarketModelSpec().parameter_count()  # 995970
```

Sessions are in calendar order, stocks are sorted by name and tokens are in the panel's order, so
the order of the input rows changes nothing. `digest` identifies a batch.

A stock that lacks a token on a session is treated as absent that day and listed in `incomplete`;
nothing is filled in. Sessions whose labels have not matured by `as_of` stay in the batch without
labels and are listed in `not_matured`.

`align_day(session, rows)` aligns one served day. By default its cut is the decision time the rows
themselves state, so it cannot notice a day served too early: that rests on the panel's
point-in-time view, which the rows were built from. Pass `as_of=` from an outside clock to have rows
decided after it refused (`token_lookahead`).

| Refusal | Cause |
|---|---|
| `token_not_invariant` | A field that is not one of the panel's ratios and ranks, such as a price |
| `token_lookahead`, `label_lookahead` | A token or label that was not yet known at `as_of` |
| `session_missing`, `session_misaligned` | A session left out, skipped, repeated, out of order or mislabelled |
| `label_session_missing`, `label_misaligned` | Labels that do not cover the batch or fit its grid |
| `data_label_mixed` | Synthetic and other rows together |
| `token_digest_mismatch` | Rows built with other token definitions |
| `admission_required` | A batch or targets without a valid synthetic admission, or from two panels |
| `batch_invalid` | A batch built by hand or edited after it was aligned |

Every refusal is a `MarketModelRefused` with a `reason` and a `detail`.

## Which data may be read

`admit_panel(panel, purpose="training")` admits a synthetic panel: one with the `synthetic` label and
only the synthetic generator as its source. If the label and the sources disagree, or the caller's
`synthetic=` differs from the panel, it refuses with `synthetic_marker_contradicted`.
`token_batch`, `day_batch` and `training_batch` call it first, so a real panel gives no batch.

The batch carries the resulting `Admission`. `align_targets`, and the workload's `train_steps` and
`forecast_batch`, refuse a batch without one (`check_batch`). `align_tokens` and `align_day` also take
bare rows, without a panel. Unless given an `admission`, they return a batch that can be looked at but
neither trained on nor given labels.

Any other panel is real data, and is refused for training and for evaluation alike:

1. `parity_required`, or the parity package's own code, until each of the two outputs has a logged,
   passing [training/serving parity record](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-parity/README.md)
   for exactly this code, shape, output, set of weights and machine.
2. `parity_flips`, unless every comparison in those records has zero flips.
3. `real_training_closed`, always. **Real training stays closed until baseline qualification passes,**
   and no argument opens it.

`model_code_digest` ties a parity record to one model. The parity package's own digest covers source
files only, so without this a record for one shape or set of weights would also pass for another.

`source_digest`, `weights_digest`, `expected_spec_digest` and `hardware` are inputs that the caller
gives to `require_zero_flip_parity`. It compares the records with them but cannot check that they
describe what will run. Compute the first two from the actual source files and weights each time, and
take the third from the parity spec you mean to hold the model to. Never pass cached values, or values
read from the record itself.

## Workload contract

`RunManifest` and `manifest_digest` record what a synthetic run was made of. `check_heads` checks
that an output has exactly the two horizons, `synthetic_forecast_file` writes them in the forecast
format, always labelled synthetic, and `check_paths` compares a model's training and serving paths
once. That is a quick look, not a parity pass.

## Limitations

- The gate reads labels and records. It cannot recognise real data whose label and sources were both
  forged, and the parity records' digests have no key.
- An `Admission` guards against mistakes, not against code that sets private fields. `align_tokens`
  checks that rows given with one are labelled synthetic, not that they came from that very panel.
- The workload's one-day path, `forecast_day`, sees rows without a panel. It checks their synthetic
  label, not an admission.
- `align_tokens` checks the rows it is given. It cannot tell whether they were computed correctly.
- A record's hardware is the caller's claim, and so are the digests it is compared with.

Tests: `tests/test_trading_marketmodel.py`. None needs PyTorch.
