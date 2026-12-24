# trading-baseline: the stage-1 baseline

A reviewed recipe, not a published image. One CPU stage reads a feature table, fits a ridge or
LightGBM on 20 price features, and writes `tessera-trading-forecast-v1` files for the model and its
comparators, plus the plan's `trial_count` declaration. It ships no data and no result, and it
makes no claim that any of these forecasts has skill.

**What is tested.** `tests/test_trading_baseline_workload.py` runs `entry.py` with the ridge on
made-up data, labelled synthetic, with no dependency outside the repository. The LightGBM path and
the image build are not covered by the test suite.

## Input

`--features` is a `.csv` or `.jsonl` table with one row per name and as-of time:

| Column | Meaning |
|---|---|
| `as_of` | information cutoff, `YYYY-MM-DDTHH:MM:SSZ` |
| `instrument` | internal instrument id |
| the 20 names in `baselines.PRICE_FEATURES` | value as of `as_of`; blank or null when unknown |
| `label` | realized target; blank when not known |
| `label_known_at` | when the label became known; set exactly when `label` is |

Other columns are ignored. `baselines.price_features` computes the features from total returns,
dollar volume and the same-day range. The point-in-time panel package is expected to supply this
table; until its columns are merged, this list is the contract.

A row trains a model only if its `label_known_at` is at or before the forecast's `as_of`.

## Run

    /tessera/bin/run --features /inputs/features.csv --out /outputs \
      --model ridge --config '{"penalty": 0.1}' --config '{"penalty": 1.0}' \
      --target residual_return --horizon 1 --stage-key fold0 --rule-id <plan rule>

- `--config` is a JSON object over the model's defaults (`RIDGE_DEFAULTS`, `LIGHTGBM_DEFAULTS`).
  Repeat it to try several. The choice is made by mean daily rank IC on the last fifth of the
  training dates, and the winner is then refitted on all known labels.
- `--as-of` may be repeated; the default is the last as-of time in the table. Each is refitted.
- `--synthetic` labels every forecast file and `run.json` as synthetic.
- Existing output files are never overwritten. Any refusal exits 2.

## Output

| File | Content |
|---|---|
| `<producer>__<as_of>.jsonl` | one forecast file each for the model, `random_ranking`, `momentum_12_1`, `volatility_timed_momentum`, `reversal` and `low_volatility` |
| `trial_count.json` | the `trial_count` stage declaration, canonical JSON |
| `run.json` | inputs digest, configurations, the choice per as-of time, and fingerprints |

The model file has rank scores, and quantiles when at least 100 held-out residuals exist. The
quantiles are the prediction plus the held-out residuals' quantiles, so their width is the same for
every name; they are a simple reference, not a calibrated range.

`trial_count.json` counts the model configurations tried. The comparators are fixed in advance and
nothing is chosen among them, so they are not counted. The count is declared by this code; nothing
observes it. Core refuses `trial_count` at scoring time until its enforcement ships.

## Build (operator)

Run from the repository root. There is no default base. Use an official Python 3.12 image on Debian
bookworm, resolve it to its linux/amd64 digest (`docker buildx imagetools inspect <tag>`), and pass
it without the tag:

    docker build --platform linux/amd64 -f workloads/trading-baseline/Dockerfile \
      --build-arg BASELINE_PYTHON_BASE=<repo>@sha256:<digest> \
      --build-arg DEBIAN_SNAPSHOT=<YYYYMMDDTHHMMSSZ> .

The build refuses a base that is not digest-shaped, another architecture, Python or Debian release,
or a malformed timestamp. `requirements.lock` pins each wheel by sha256. Record the pushed image
digest with the base digest, the snapshot timestamp and the commit of this recipe.
