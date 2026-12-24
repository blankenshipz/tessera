# trading-diagnostics-lightgbm: the synthetic-only LightGBM arm

One CPU stage reads a pre-registration, synthesizes its panels, fits the blended objective with
LightGBM, and judges it by the smoothing control's cut rules. It is a diagnostic: its result is
never a gate number or a verdict on a strategy, and nothing reads it back to decide anything.

**Synthetic data only.** The stage has no option for a data file. A pre-registration that declares
other evidence is refused with `not_synthetic`, and so is any other data given to the fitter it
uses.

**What is tested.** `tests/test_trading_diagnostics_lightgbm_workload.py` runs the stage with a
deterministic stand-in trainer. The test with the real library is skipped where LightGBM is not
installed.

## Run

    ./run --prereg prereg.json --expected-digest <sha256 recorded before the run> \
      --cost-bps 10 --train-sessions 60 --ridge-penalty 0.01 [--out NEW_FILE]

The options are those of `tessera trading diagnostics persistence`, and mean the same. All but
`--out` are required. Get the digest with `tessera trading diagnostics prereg FILE` and record it
before the run. The values above show the form; they are not recommendations.

`python3` needs `tessera-control` and `tessera-trading-diagnostics` with its dependencies, and the
wheels pinned in `workloads/trading-baseline/requirements.lock` (CPython 3.12, linux/amd64).
LightGBM also loads the system library `libgomp1`. There is no image recipe for this stage.

## What is compared

- **Controls:** the ridge fitted with the plain objective, as it is and smoothed with every
  pre-registered factor. They are the same as in the persistence study.
- **Learned:** the blended objective, fitted by LightGBM on the same rows and features.

The digest check, the turnover match, the book and the cut rules are the persistence study's own
code. The two arms differ in the model as well as in the objective, so the result does not say which
of them made the difference. A pre-registration that names a `change_penalty` is refused with
`fitter_objective_unsupported`: that objective is defined for the ridge only.

The LightGBM settings are constants of `tessera_trading_diagnostics.fitters`: one configuration, a
fixed seed and one thread. There is no option to try others. The pre-registration's digest does not
cover them, so the report records them under `construction.fitter`: `name` is `lightgbm`, and
`settings` holds `trainer` (the library and its version), `params` and `num_boost_round`.

## Output

Deterministic JSON on stdout, and in `--out` if given, labelled `"evidence": "synthetic"` and
`"diagnostic_only": true`. `report` has every arm of every cell and `study_results`, which is `cut`
or `survives`. The same inputs give the same bytes with the same library versions and machine type.

A refusal prints `code: detail` on stderr and exits 2; so does a missing option, with the usage. An
existing file is never overwritten. Without LightGBM the code is `lightgbm_unavailable`.
