# tessera-trading-parity

The training/serving parity check (R1) of the **Trading** module of Tessera. It checks that a model
gives the same forecast in training mode (one batch over the whole history) and in serving mode (one
day at a time). A difference usually means that training used something serving cannot have, such as
later data.

It runs on synthetic panels with planted events only, and a panel with any other label is refused.
It uses the standard library and the Trading peer packages, is deterministic, and places no orders.
A pass is evidence about code on synthetic data. It says nothing about forecast quality.

## Example

```python
import tempfile
from pathlib import Path

import tessera_trading_parity as parity
from tessera_trading_book import PlannerConfig
from tessera_trading_panel import SynthSpec, synthesize, token_definition_digest
from tessera_trading_parity.reference_model import reference_model

work = Path(tempfile.mkdtemp())
spec = parity.ParitySpec("r1-synthetic", max_abs_difference=1e-9, max_flip_count=0)
parity.write_spec(spec, work / "spec.json")
parity.create_history(work / "runs.jsonl")  # once per log

code = parity.code_path_digest()  # for your own model: code_path_digest("my_model.py", ...)
hardware = {"device": "cpu"}
record = parity.run_and_record(
    work / "spec.json",
    work / "runs.jsonl",
    model_factory=reference_model,
    panel=synthesize(SynthSpec(seed=7, sessions=80, names=14)),
    code_digest=code,
    hardware=hardware,
    planner=PlannerConfig(cost_bps_per_side=5.0),
)
record.write(work / "record.json")
print(record.verdict, record.blocked_by)  # pass ()

checked = parity.require_parity_pass(  # raises ParityRefused unless everything holds
    work / "record.json",
    code_digest=code,
    token_digest=token_definition_digest(),
    hardware=hardware,
    history=work / "runs.jsonl",
    expected_spec_digest=parity.spec_digest(spec),
)
print(checked.plan_terms()["measured_flip_rate"])  # 0.0
```

## A model under test

`model_factory` returns a new, equal model on each call. The model has the three
methods of the `harness.ForecastPaths` protocol:

- `train_path(chunk)` returns `{session: {entity: score}}` for exactly the chunk's sessions, with an
  empty forecast where nothing is scored. Take rows from `chunk.rows()`. The chunk's panel ends at
  its last session and never holds the planted truth.
- `initial_state()` returns the state before the first session.
- `serve_path(state, day)` returns `(forecast, new state)`. It is called once per session in calendar
  order, and `day` holds only `session` and that session's `rows`.

Each path runs on its own copy of the model. Scores must be finite numbers.
`reference_model` subtracts each name's mean score so far, and both paths agree exactly.
`failing_reference_model` takes that mean over the whole chunk in training, which is a leak.

## What is measured

- **Tabular control.** `build_batch` and `build_single_date` must give the same rows bit for bit, with
  no tolerance. A mismatch is a `pipeline_defect` to fix in the data pipeline, not a model failure.
- **Largest absolute difference** between the paths over every session and name. A forecast that only
  one path made counts as infinite.
- **Decision flips.** Each path is planned by the rank-buffer planner with its own book, starting
  empty. A flip is a name whose entry, retain or exit decision differs. One flip can cause later
  ones, and each is counted.
- **Rerun.** Both paths run again with a new model on a reloaded panel, in the same process. The record
  says whether the result was bitwise equal and gives the largest difference. It also counts, for
  each path, the decisions that flipped between the recorded run and the rerun.

Each perturbation compares the unperturbed forecasts with the perturbed ones, and training with
serving on the perturbed input. Differences and flips are measured in both.

| Perturbation | Change |
|---|---|
| `late_corporate_action` | A split and a dividend become known 5 sessions late |
| `universe_change` | Names planted to enter and leave the universe do not |
| `halt` | The planted halt does not happen; the halted run is also repeated |
| `padding` | Filler names, retracted rows, an unread field, 3 empty sessions at each end |
| `shard_boundary` | Serving in shards of 7 and 30 sessions that hand over only the state |
| `batch_size` | Training in batches of 16 and 33 sessions, each with the history before it |
| `batch_order` | Rows and sessions given in reversed and shuffled order |

The first three change the data, so only forecasts decided before the change must stay the same. The
other four change only its form, so all forecasts must. One that cannot be tested, for example
because the panel lacks the event, is `not_applicable`, and that blocks a pass.

## The spec

A pinned spec file is `{"spec": {...}, "digest": "<sha256>"}`. The digest covers the spec's canonical
JSON, and loading refuses a mismatch. All three fields are required, none has a default, and unknown
fields are refused:

| Field | Meaning |
|---|---|
| `spec_id` | A non-empty name |
| `max_abs_difference` | The largest allowed difference: finite, at least 0 |
| `max_flip_count` | An integer of at least 0. It is recorded for a locked plan, but excuses no flip |

Write it with `write_spec(spec, path)`, which never overwrites. No command does this.

## The record

A record is canonical JSON with the format `tessera-trading-parity-record-v1` and the label
`synthetic`. It holds the spec, the digests of the spec, code, tokens and panel, the hardware, the
planner settings, every figure above, `blocked_by`, `classification` (`ok`, `parity_failure` or
`pipeline_defect`), `verdict`, `history` (its place in the run log) and its own `record_digest`. It
holds no time. Loading a record recomputes its verdict from its figures.

The verdict is `pass` when `blocked_by` is empty, and `blocked` otherwise. The reasons are:

| Reason | Cause |
|---|---|
| `pipeline_defect` | The tabular control failed |
| `missing_pairs` | Only one path made some forecast |
| `difference_above_tolerance` | The paths differ by more than the spec allows |
| `rerun_above_tolerance` | The rerun differs by more than the spec allows |
| `rerun_flips` | Either path's decisions flipped in the rerun, however small the difference |
| `rerun_nothing_compared` | A path led to no decision in either run |
| `flips` | Any decision flipped, whatever `max_flip_count` says |
| `no_decisions_compared` | Neither path led to a decision |
| `perturbation_not_checked:<name>` | That perturbation was not applicable |
| `perturbation_above_tolerance:<name>`, `perturbation_flips:<name>`, `perturbation_nothing_compared:<name>` | As above, under that perturbation |

A rerun within the tolerance and without flips, but not bitwise equal, does not block. The record
states it.
`record.plan_terms()` returns the tolerances, the measured differences, the flip count and rate, the
rerun's differences and flips, the verdict and the record and spec digests, for a locked plan to
carry. Carrying them does not change a verdict.

## The run log

Every completed run is logged, passing or blocked, in a file of hash-chained JSON lines. An entry
holds the run's number and verdict and the digests of its spec, record, code, tokens and hardware. The
first recorded run pins the spec: a different one is refused before anything runs, because its tolerances
could have been chosen after seeing a result. A log is started only by `create_history` or
`--new-history`, so a missing file is refused, not taken for an empty log. `build_record` alone gives
an unlogged draft, which the hook refuses.

A blocked run withdraws every earlier pass in the log with the same code, tokens and hardware,
whatever its panel or planner. To continue, run the check again and present the new passing record;
the blocked run stays in the log. **Use one log per model.** The code digest does not say which model
in the listed files ran, so a blocked run of one withdraws the pass of another with the same digest.
The command's `reference` and `failing` models are such a pair.

## The blocking hook

`require_parity_pass(record, *, code_digest, token_digest, hardware, history,
expected_spec_digest=None)` returns the checked record or raises `ParityRefused`. Its `code` is one of
these. When several apply, only one is reported, and the table does not say which:

| Code | Cause |
|---|---|
| `parity_history_required` | No run log was named |
| `digest_invalid`, `hardware_invalid` | A malformed argument |
| `parity_record_invalid` | Not a record, changed, or unreadable |
| `parity_history_missing`, `parity_history_invalid` | The log does not exist, or is not intact |
| `parity_record_not_logged` | The log does not hold this record, or disagrees with it |
| `parity_spec_newer_than_first_run` | Judged by a spec other than the first run's |
| `parity_spec_changed` | Judged by a spec other than `expected_spec_digest` |
| `parity_blocked` | The verdict is `blocked` |
| `parity_code_changed`, `parity_token_changed`, `parity_hardware_changed` | Run the check again |
| `parity_later_run_blocked` | A later run with the same code, tokens and hardware was blocked |

The caller states what it is about to run with, not what the record says. Pass
`expected_spec_digest`: without it, the hook accepts whatever tolerances the log's first run used.

## Command line

```sh
tessera trading parity --state-dir <state> run --spec spec.json --history runs.jsonl --new-history \
    --output record.json
tessera trading parity --state-dir <state> verify --record record.json --history runs.jsonl
```

`--state-dir` goes before the verb and defaults to `$TESSERA_STATE_DIR` or `.`. Both verbs refuse with
`trading_module_disabled` unless the trading module is enabled on that instance.

| `run` option | Meaning |
|---|---|
| `--spec FILE` | The pinned spec (required) |
| `--history FILE` | The run log (required) |
| `--new-history` | Start the log; refused if the file exists |
| `--model reference\|failing` | The built-in model to check (default `reference`) |
| `--seed`, `--sessions`, `--names` | The synthetic panel (defaults 24, 120, 24) |
| `--code-digest SHA256` | Refuse unless the installed code has this digest |
| `--hardware JSON` | The hardware descriptor (default: this machine's) |
| `--output FILE` | Also write the record to a new file |

`verify` requires `--record FILE` and `--history FILE`. `--spec FILE` also refuses a record judged by
another spec (`parity_spec_changed`). `--code-digest`, `--token-digest` and `--hardware` state what is
about to run, and default to what is installed and to this machine.

`run` prints the record. `verify` prints the plan terms with the code digest, token digest and
hardware. Exit codes: 0 for a pass, 2 for a refusal or a usage error (reason on stderr), 3 when `run`
finished with the verdict `blocked`. A blocked record is still printed, logged and written.
The command checks only the built-in models. Check your own through the Python API.

## Limitations

- **The digests have no key.** Someone who can write the run log can delete or replace it, cut runs off
  its end, or log a forged record, and nothing here detects it. That needs an external anchor, such as
  the latest entry digest kept where that person cannot write.
- **No stage on real data calls the hook yet.** Only `verify` and the market model skeleton's data gate
  run `require_parity_pass`, and the record is not
  yet a declared receipt output. Until then, a missing pass stops nothing by itself.
- **Training only through `build_batch(chunk.panel)` cannot pass.** That builder sorts its rows, so a
  new order never reaches the model, `batch_order` is `not_applicable`, and the run is blocked. Use
  `chunk.rows()`.
- **The code digest is limited.** It covers the parity, panel, historical data, book and
  `tessera_trading` packages and the model files you list, not what those import in turn.
- **The hardware descriptor is a claim.** The caller supplies it and nothing verifies it.
- **The rerun shares the process**, so a dependence on something fixed per process, such as string
  hashing, is not caught.
- **There is one rerun.** The perturbations are compared with their own unperturbed run, not with the
  recorded one, so a model factory whose output changes only from its third call on is not caught.
