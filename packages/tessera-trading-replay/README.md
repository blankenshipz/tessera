# tessera-trading-replay

The walk-forward replay gate of the **Trading** platform of Tessera. A contestant must pass its own
rule on the 2005 to 2022 replay before it enters a season. This package runs the replay in the
right order, records it, applies the rule, and measures the monitor figures a season gate card
needs. It is a separate distribution; a `tessera-control` install never includes it.

A pass **admits to a season and promotes nothing**. No output here is a gate verdict.

| Module | What it does |
|---|---|
| `schedule` | Event order (predict, mature, score, update) and `run_replay` for a contestant's callables |
| `ledger` | Hash-chained file of settings tried, weight versions, fingerprints and scores |
| `rules` | `c_vs_a` and `d_sim_vs_d_rec`, pinned by digest before the first run |
| `calibrate` | Clip scale, minimum detectable edge, power and the rollback threshold |
| `card_inputs` | Those figures as `tessera-trading-season-gate-card-v1` fields |
| `cli` | `tessera trading replay ...` |

## Choices to know about

- **Dates.** Every decision day and label-window end must fall from 2005-01-01 to 2022-12-31. A
  label window that runs into 2023 is refused, so the last days of 2022 drop out for longer
  horizons. In free-form values (settings, predictions, outcomes, card text) any written date from
  2023-01-01 on is refused, including an exclusive end bound; earlier dates are allowed there,
  because a setting may name a training history that starts before 2005. Bare years and integers
  are not read as dates. What a contestant's own code reads is outside this check.
- **No clock in the ledger.** Today's date is in the sealed window, so entries carry an order, not a
  time.
- **A label closes after its decision day.** On one day the prediction is recorded first and labels
  closing that day mature after it.
- **No dropped days.** A run cannot finish while a prediction has no score.
- **Attempts** are counted when a run starts. One attempt is a distinct contestant, settings digest,
  pairing (architecture, data, seeds, schedule) and initial weights digest, so another seed, another
  set of days or other starting weights is another attempt; only an identical rerun is not. The
  digests are the caller's: a change that they do not reflect is not counted. Attempts are counted
  within one ledger file: a new file starts at zero, so keep one per program and record its head
  digest elsewhere (`--expected-head`). That digest also reveals a cut-off tail.
- **Attempts in the deflated Sharpe.** `attempts` (or `ledger.trial_declaration(...)`) exports the
  total as a core `trial_count` stage declaration. `configurations_digest` is the sha256 of the
  canonical JSON of the sorted attempts, each a list of the contestant and the digests of settings,
  architecture, data, seeds, schedule and initial weights. Nothing binds it by itself:
  the locked plan must declare the same name and rule id, and the gate stage must output exactly
  the bytes of `declaration_json`, with no final newline. The printed object around it is not the
  declaration. Export after the last run starts; a later attempt is not in an earlier export. Core
  adds the count less one, because it already counts the scored run.
- **The metric is outside the card.** A season gate card has no metric field, so `card-inputs` gives
  `calibrated_metric` and `metric_check_required` beside `gate_card`. Whoever uses the card must
  check that metric against its `daily_statistic`.
- **No defaults.** Every margin, level and tolerance is a required input. See the docstring of
  `rules` for what each check compares.
- **A cut contestant stays cut.** A shift-benchmark verdict `{"contestant": ..., "verdict": "cut"}`
  is written to the ledger, and leaving it out later changes nothing.
- **Provenance.** Figures are `replay` only for a ledger labelled `real`, which needs a locked plan.
  Synthetic ledgers export `toy`, because a gate card has no field that would say "synthetic".
  `card_inputs` refuses a calibration whose provenance, data label and plan digest disagree. Its
  digest has no key, so a record rewritten consistently is not caught; the `card-inputs` command
  calibrates from the ledger instead of reading a record.
- **`real` is an operator claim.** Nothing here verifies it. Runs start only through the Python API,
  and nothing ties `pairing.data` to the data named in the locked plan.
- **The locked plan** is checked by the command line against the instance. The library takes the
  plan digest it is given.
- **False alarms need seasons.** A 5% rate needs at least 20 replayed seasons, and 18 years do not
  hold 20 separate 250-day ones. Use shorter seasons, or `resampled_seasons`; the output reports
  how many separate seasons there are. A rate that cannot be reached is refused.

## Use

```python
ledger = ReplayLedger.create("replay.jsonl", data_label="synthetic")
rules.pin(ledger, rule)                     # before any run
run_id = run_replay(ledger, contestant="C", settings={...}, pairing={...}, ...)
ledger.finish_run(run_id, book={"turnover": 3.1, "max_drawdown": 0.12})
rules.evaluate(ledger, rule, candidate_run="run-2", comparator_run="run-1")
```

```sh
tessera trading replay --state-dir <state> open --ledger replay.jsonl --data-label synthetic
tessera trading replay --state-dir <state> pin --ledger replay.jsonl --input rule.json
tessera trading replay --state-dir <state> rules --ledger replay.jsonl --input compare.json
tessera trading replay --state-dir <state> calibrate --ledger replay.jsonl --input calibrate.json
tessera trading replay --state-dir <state> card-inputs --ledger replay.jsonl --input card.json
tessera trading replay --state-dir <state> ledger-verify --ledger replay.jsonl
tessera trading replay --state-dir <state> attempts --ledger replay.jsonl \
    --name replay-settings --rule-id every-setting-tried --stage-key gate
tessera trading replay --state-dir <state> schedule --data-label synthetic --input steps.json
python -m tessera_trading_replay.cli replay ledger-verify --ledger replay.jsonl   # no instance
```

`pin` and `rules` append to the ledger. Runs need a contestant's Python callables, so they have no
command.

| Input | Fields |
|---|---|
| `rule.json` | `format` (`tessera-trading-replay-rule-v1`), `rule`, and every field of that rule |
| `compare.json` | `rule`, `candidate_run`, `comparator_run`, optional `shift_benchmark_verdict` |
| `calibrate.json` | `settings`, `metric`, `candidate_run`, `comparator_run` |
| `card.json` | `calibration` (as `calibrate.json`), `card` (the text fields and `names_primary`) |
| `steps.json` | `steps`: a list of `{"decision_day", "label_closes"}` |
