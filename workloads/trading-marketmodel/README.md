# trading-marketmodel: the market model skeleton

The PyTorch side of
[tessera-trading-marketmodel](../../packages/tessera-trading-marketmodel/README.md): the model, a short
training run and the training/serving parity check. It runs on **synthetic data only**, on the CPU, in
float64. It ships no weights and no result, and makes no claim of skill.

| File | Content |
|---|---|
| `model.py` | `MarketModelTransformer`, its one-session `step`, seeding, training steps |
| `parity_adapter.py` | The model as the parity check's `ForecastPaths`, one per output |
| `entry.py`, `run` | The command |

## Setup

There is no image recipe yet. Use a Python 3.11+ environment with `tessera-control` and PyTorch; the
Trading packages are taken from the checkout. The tests were last run with PyTorch 2.16.0 (CPU) on
Python 3.12. Point `MARKETMODEL_PYTHON` at that interpreter, or have it as `python3`.

## Run

    workloads/trading-marketmodel/run spec --check-model
    workloads/trading-marketmodel/run smoke --steps 3 --out /tmp/marketmodel-smoke
    workloads/trading-marketmodel/run parity --out /tmp/marketmodel-parity

- `spec` prints the shape, digest and exact parameter count. It needs PyTorch only with
  `--check-model`, which also builds the model and counts.
- `smoke` trains on one synthetic panel and writes `manifest.json`, `summary.json` and the last
  session's scores as a forecast file. A falling loss shows that the code runs, nothing more.
- `parity` checks both outputs and writes a record and a run log for each. `--horizon 1` or
  `--horizon 5` checks one, so the two can run side by side. `--train-steps N` trains first and then
  checks the frozen result.

`--config` takes JSON overrides of the shape, `--seed` sets the weights, and `--panel-seed`,
`--sessions` and `--names` set the synthetic panel. `--out` must not exist yet. Exit codes: 0 for
success, 2 for a refusal, 3 for a parity check that finished `blocked`.

`--panel FILE` reads a saved panel. One that is not synthetic is refused before PyTorch is loaded and
before anything is written. The command takes no parity evidence for real data, since
[real training is closed](../../packages/tessera-trading-marketmodel/README.md#which-data-may-be-read)
even with it.

## How the two paths stay equal

Training reads the whole history in one pass, with a mask that hides later sessions and those past the
context. Serving reads one day at a time and keeps each layer's attention inputs for the last
`context_sessions - 1` sessions. The two share weights but select the past in different ways, so their
agreement is a real check.

Stocks are sorted by name before the model sees them, and an absent stock is masked out of both
attentions, so row order and padding do not matter. In the tests the two paths differ by less than
1e-12, against a tolerance of 1e-9, with zero flips under all seven perturbations and an identical
rerun. The lag bias starts at small seeded values, not at zero, so that a lag read at the wrong index
shows even in an untrained model. This holds for the CPU in float64 with one thread. Nothing was
measured on a GPU or in float32.

Tests: `tests/test_trading_marketmodel_workload.py`. Those that need PyTorch are skipped without it,
so a default test run does not cover the model.
