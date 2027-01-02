# Trading strategy runbook

How an operator runs the strategy in `packages/tessera-trading-strategy/` on a data cut, checks the
result and scores it. It places no orders.

The strategy ranks US stocks with a simple ridge model on 20 price features. It holds the top of the
ranking, long only, trades at the next session's open, and skips trades smaller than a 10 bps band.
It can also trade on [forecasts made elsewhere](#forecasts-made-elsewhere), such as LightGBM ones,
and under [limits, an envelope and a guard](#limits-envelope-and-guard).

**Read this first**

- A score made today is a **baseline number, not a gate result**. See
  [What a score means today](#what-a-score-means-today).
- The holdout stays sealed. Every date must be before **2023-01-01**.
- Vendor rows, returns files and scores are private. See
  [What is never uploaded](#what-is-never-uploaded).

**What exists now**

| Part | State |
|---|---|
| `tessera trading strategy run`, `check` and `score` | available |
| Stage image recipe, `workloads/trading-strategy/` | available; the test suite does not build it |
| Evaluation, stress, snapshot and trial-export adapters | Python functions only, no command |
| `tessera trading strategy paper authorise`, `execute` and `monitor` | available; simulation only, needs `tessera-trading-tournament` |
| `tessera trading strategy paper day` and `abandon-day` | available; one whole paper day, needs `tessera-trading-tournament` and `tessera-trading-snapshot` |
| `POST /data/cuts/adopt` (one segmented snapshot from several cuts) | available (owner only); see [Research data](research-data.md#adopt-them-as-a-snapshot) |

## Two experiments, in plain words

1. **Synthetic check.** Made-up prices, once with a planted edge and once without. It tests the
   plumbing: a real edge must be found, and an absent one must not. It says nothing about markets.
   `tests/test_trading_strategy_runner_synthetic.py` does this in process, without the image, a
   campaign or a score.
2. **Real-data baseline.** Past US stock prices up to the end of 2022. For each day, the model is
   fitted only on what was known by then, and its ranking is traded at the next open. It asks
   whether this simple strategy earned anything. It is a first number to compare later models with.

## 1. Prepare the inputs directory

```text
inputs/
  strategy-spec.json          the settings of the run
  <any-name>/                 a cut: a directory that holds dated-rows.json and its rows
  <another-name>/             more cuts, if any; all are joined
  security-master/            optional, real data
    vendor.jsonl              required in this directory
    edgar.jsonl               optional
    review.jsonl              optional
    final-return-policy.json  optional; default: the security master's default policy
  final-returns.json          optional, synthetic data only
  security-types.json         optional: price entity to vendor type
  forecasts/                  only with a forecast_source in the spec
```

Rules for the inputs:

- Every direct sub-directory with a `dated-rows.json` is read as a cut. Remove those you do not want.
- Cuts must be in `vintages` mode (every release of a value, not only the latest). A `latest` cut is
  refused with `latest_mode_forbidden`. All cuts must have the same `as_of`.
- Both the single-file (v1) and the segmented (v2) cut formats are read. Each rows file is checked
  against the sha256 in its manifest. Nothing checks the manifest itself: compare its digest with
  the one you approved.
- Give `security-master/` or `final-returns.json`, never both. The second is a list of
  `{"entity", "last_session", "value", "basis"}`, and is refused unless the spec is synthetic. It
  may also be in a sub-directory, as `<any-name>/final-returns.json`, but only one may be given.
- Without either, a delisted name has no final return. Its last label is excluded, and a holding in
  it stays at its last price, which `max_unresolved_delisting_share` limits. For real data, supply
  the security master.
- With `security-types.json`, a map such as `{"historicaldata.net:lc:...": "CS"}`, every universe keeps
  [common stock only](trading-module-v1.md#universe-security-types-and-weights). The map becomes part of
  the panel digest. **Without it, ETFs and other funds can be in the universe**: the security master
  alone does not switch the filter on. It may be in a sub-directory, but only one may be given. A map
  that names none of the priced entities is refused (`security_types_unmatched`).

### The spec

An example for real data. The universe size and the two maximum shares are illustrations: choose
them before looking at any result.

```json
{
  "target": "open_to_open_1d",
  "horizon": 1,
  "universe_size": 500,
  "max_excluded_label_share": 0.02,
  "max_unresolved_delisting_share": 0.0,
  "start_date": "2010-01-04",
  "end_date": "2022-12-28",
  "capital_usd": 1000000
}
```

| Field | Meaning |
|---|---|
| `target`, `horizon`, `universe_size` | required, no default; `target` must be `open_to_open_1d` and `horizon` 1 |
| `max_excluded_label_share` | required, no default, 0 to 1; the largest share of labels that may be missing |
| `max_unresolved_delisting_share` | required, no default, 0 to 1; the largest share of periods in which the book may carry an ended name that has no usable final return |
| `rank_buffer` (70) | a holding is sold when it falls out of this top percentage of the ranking; entry is the top 50% |
| `band_bps` (10) | smaller weight changes are not traded |
| `cost_bps_per_side` (10) | cost of each buy and of each sell |
| `calendar` (`nyse`) | `rows` takes sessions from the data, synthetic data only |
| `synthetic` (`false`) | must match the cuts' source labels, or the run is refused |
| `start_date`, `end_date` | first and last decision session, inclusive |
| `sealed_window_start` (`2023-01-01`) | may be earlier, never later |
| `replay_policy`, `seed` | only `next_open` is accepted; `seed` is 0 by default |
| `model_kind` (`ridge`) | without a `forecast_source`, only `ridge`, which the run fits itself; with one, the producer its files name |
| `forecast_source` | optional: [forecasts made elsewhere](#forecasts-made-elsewhere) |
| `limits`, `envelope`, `guard` | optional: [limits, envelope and guard](#limits-envelope-and-guard) |
| `capital_usd` (1,000,000) | scales the participation figures and `limits.max_participation`; not part of the spec digest |
| `trials` | optional: `name`, `rule_id`, `stage_key` and `configurations`, the list of **every** configuration tried |

An unknown field is refused. Without `trials`, the run declares one configuration, its own, under
`strategy_trials`, `strategy_trials_v1` and stage `strategy`. If you tried more, list them all. That
includes every configuration tried to make external forecasts: the run cannot know of them.

A spec that leaves out the four optional sections has the same digest, and its run the same output
files, as before they existed.

### Forecasts made elsewhere

With a `forecast_source`, the run fits nothing. It takes its rank scores from `forecasts/` in the
inputs, and `model_kind` names their producer:

```json
{
  "model_kind": "lightgbm",
  "forecast_source": {"layout": "files", "bundle_sha256": "<sha256>"}
}
```

| Field of `forecast_source` | Meaning |
|---|---|
| `layout` | required; `files` or `bundle`, below |
| `bundle_sha256` | optional: the sha256 of all the files as one bundle, in either layout. `check` and `run_settings.json` give it |
| `files_sha256` | optional: `{"<file name>": "<sha256>"}` for **every** file |

| Layout | What `forecasts/` holds, and nothing else |
|---|---|
| `files` | one `<producer>__<as_of>.jsonl` for each decision session, such as `lightgbm__20110122T010000Z.jsonl` |
| `bundle` | one `forecasts.jsonl`, exactly as an earlier run wrote it. A ridge run's own bundle, with `model_kind` `ridge` and the same cuts and settings, gives the same `periods.json` |

The files are in the `tessera-trading-forecast-v1` format, as `workloads/trading-baseline/` writes
them. Run that workload with `--target open_to_open_1d --horizon 1` and one `--as-of` for each
decision session. It also writes comparator files, `run.json` and `trial_count.json`: copy only the
files of the producer you want. Quantile and sample rows may stay in the files; the book does not
read them.

Each file is checked before anything trades, and a refused run writes nothing:

| Refusal | Meaning |
|---|---|
| `forecast_source_invalid` | `forecasts/` is missing or empty, holds a file that is not of the layout, or the bundle is malformed |
| `forecast_file_invalid` | a file is not in the format, not in its canonical bytes, or not named as above |
| `forecast_producer_mismatch` | the producer in the file is not `model_kind` |
| `forecast_synthetic_mismatch` | the file is labelled synthetic and the spec is not, or the reverse |
| `forecast_as_of_mismatch` | the file's `as_of` is not exactly the decision time of a session of the run, or its name gives another time |
| `forecast_session_missing` | a decision session has no file |
| `forecast_without_scores` | a file has no rank scores for the spec's `target` and `horizon` |
| `forecast_names_missing` | a universe member that has features at that decision time has no score |
| `forecast_names_unexpected` | a scored name was not in the universe at that decision time |
| `forecast_digest_mismatch` | a file, or a line of the bundle, does not have the sha256 given for it |

- **Names.** The scores must cover the names the ridge would have scored: every universe member with
  a feature row at that time. A member without one, such as a recent listing, may be scored too.
  The universe is the run's own, built only from what was known at that time.
- **Not checked: how the forecasts were made.** `as_of` is what the producer states. The run cannot
  show that the model saw no later data, so review the producer and its training rows yourself.
- `check --inputs` makes all of these checks except the two on names, which need the features.
- The files leave in `forecasts.jsonl` byte for byte as they came. `run_settings.json` gains
  `forecast_source`: the layout, producer, number of files and `bundle_sha256`.

### Limits, envelope and guard

Three optional sections make the book's own controls act during the run, so a breach changes the
book and every return after it. No setting is on by default, except `min_coverage` in an `envelope`.
The values below are illustrations. Choose yours before looking at any result.

```json
{
  "limits": {"max_position_weight": 0.05, "max_turnover": 0.2, "mandatory": ["position"]},
  "envelope": {"version": "v1", "effective_date": "2010-01-04", "min_coverage": 0.9},
  "guard": {"max_drawdown": 0.15, "fallback_mode": "wind_down", "wind_down": [0.5, 0.25, 0]}
}
```

| Section | Fields | What a breach does |
|---|---|---|
| `limits` | `max_position_weight`, `max_gross`, `max_turnover` (per period, half of buys plus sells), `max_participation` (share of average daily volume, at `capital_usd`), `mandatory` | trims the plan. What is cut stays in cash. Soft and `mandatory` limits (`position`, `gross`, `participation`) differ in what they may sell, below |
| `envelope` | `version` and `effective_date` (required, not after the first period), `min_coverage` (0.98), `max_input_age_sessions`, `min_dollar_volume`, `low_overlap` (`review_below`, `hold_below`), `fallback_mode` (`hold`), `wind_down` | a failed coverage or age check, or an overlap below `hold_below`, replaces the plan: `hold` trades nothing. For a failed check, `wind_down` cuts the book by the schedule instead. A name below `min_dollar_volume` is sold and not bought |
| `guard` | `max_position_weight`, `max_gross`, `max_price_shock` with `shock_max_weight`, `max_drawdown`, `max_period_loss`, `fallback_mode` (`hold`), `wind_down` | acts last and only cuts. A drawdown or period loss above its limit blocks every buy while it lasts (`hold`), or starts the schedule, which then runs to its end (`wind_down`). Both are measured before trading costs, below |

- **Soft limits sell too.** A holding that drifts above a soft limit is sold down to it, but only as
  far as `max_turnover` and `max_participation` allow, so the book can stay above the limit. A
  `mandatory` `position` or `gross` limit is met first, outside `max_turnover` and outside a soft
  `max_participation`. A `mandatory` `participation` limit forces no sale: it caps every trade, even
  those forced sales.
- **The guard measures before trading costs.** `max_drawdown` and `max_period_loss` use the book's
  value before costs, so they can trigger later than net returns suggest.
- `wind_down` lists the fractions of the starting book to hold in each period. It must not rise and
  must end at 0. **After a guard's wind-down, the book stays in cash to the end of the run.** An
  envelope's stops as soon as its checks pass.
- **Coverage** is the share of universe members with a score and a dollar volume. A recent listing
  has no features, so the ridge does not score it. In a small universe, one such name is enough to
  fail the default 0.98, and a book that starts under `hold` stays empty.
- Two envelope settings are accepted and recorded, but never change a trade.
  `max_input_age_sessions` always passes: a run with a missing session is refused, so its inputs are
  never old. `low_overlap.review_below` only marks the period `review`; `hold_below` is the one that
  acts.
- `max_turnover` also applies to the first purchases, so a low value builds the book slowly.
- These are refused, because the run has no data for them: `max_sector_weight`, `vol_min` and
  `vol_max`. So are `limits` or a `guard` that set nothing. An `envelope` always has a coverage
  rule, so one with only `min_coverage` 0 is accepted, though that rule never fails. Every bad
  setting is refused with `invalid_strategy_spec`.
- The kill switch and the turnover guard of the [stress adapter](#adapters) are not part of a run.

A run with any of the three also writes `risk_controls.json`. `configured` holds the settings,
`summary` the counts, and `periods` has for each period the limits that acted, the envelope's checks
and fallback, the guard's cuts with their reasons, and the gross weight held. Read `summary` first: a
run that spent most periods in a fallback says little about the forecasts.

### The sealed window

- Any cut row dated 2023-01-01 or later refuses the run (`sealed_window_forbidden`). Bound the cuts
  themselves; setting `end_date` is not enough.
- The last decision trades one session later, and that session must also be before 2023-01-01. The
  panel's last session never decides: it only supplies the last open.
- `synthetic: true` does not lift this rule.

### History

The first decision needs 274 earlier sessions in the cuts: 252 for the features and the rest to have
labels to learn from. An earlier `start_date` is refused (`history_insufficient`), and the message
names the first possible session. A run must have 3 to 10,000 periods.

## 2. Prepare real data

Do this on the control host. [Research data](research-data.md) has the full procedure.

1. Install the trading packages and enable the Trading module
   ([standalone instance](trading-standalone-instance.md)). Its digest changes when its code does, so
   approve it again after each such upgrade.
2. Ingest the vendor history. Check the archive, including coverage by year, with
   `tessera trading historicaldata-status <archive> --state-dir <state>`.
3. Check splits and dividends with `audit_corporate_actions(price_days(rows))` from
   `tessera_trading_historicaldata.integrity`. It has no command. Settle what it reports first: one
   unusable event stops the whole run ([known limits](#known-limits)).
4. Build the [security master](trading-security-master.md) and work through its review queue. An
   ended security still in `needs_review` has no final return.
5. Make the cuts, bounded before the sealed window:

   ```sh
   tessera data propose-cut CONNECTOR --as-of <instant> --mode vintages --event-bound 2022-12-31
   tessera data execute REQUEST_ID --expected-request-digest DIGEST
   tessera data export REQUEST_ID
   ```

`--mode vintages` is needed because the default is `latest`. A cut has a size limit (16 MiB by
default), so a long history may not fit in one. Use several cuts with the same `as_of`, or propose segmented cuts (`"format": "segmented"`) and
adopt them as one snapshot with `POST /data/cuts/adopt`
([Research data](research-data.md#adopt-them-as-a-snapshot)).

## 3. Check, then run

On an instance with the Trading module enabled:

```sh
tessera trading strategy --state-dir <state> check --inputs inputs
tessera trading strategy --state-dir <state> run --inputs inputs --outputs outputs
tessera trading strategy --state-dir <state> check --inputs inputs --outputs outputs
```

- `--state-dir` goes **before** `run` or `check`. It defaults to `$TESSERA_STATE_DIR`, then `.`.
- `--spec FILE` goes after the action, and defaults to `strategy-spec.json` in the inputs.
- The first `check` reads and verifies every input. It prints the spec digest, panel digest, cut ids,
  first and last decision session, and final-return counts. It does not build features, prices or
  the book, so a run can still be refused later.
- `run` prints the digest of each returns file. Keep this output: `run.json` has no digest of its own
  inside the directory.
- The last `check` confirms that the files are those `run.json` names and that the spec matches. It
  does not cover `run_settings.json` or `forecasts.jsonl`. It covers
  `risk_controls.json`, which must be there exactly when the spec sets `limits`, `envelope` or `guard`.

Without an instance, the same commands run as
`python -m tessera_trading_strategy.cli strategy run --inputs inputs --outputs outputs`.

Exit 0 is success. A refusal exits 2 and prints `code: detail` on stderr. Existing outputs are never
overwritten (`outputs_exist`): use a new directory for each run.

## 4. Read the outputs

| File | Content |
|---|---|
| `periods.json` | what core scores: `period` (the session traded in), `gross_return` (before costs), `turnover` |
| `legs_buys.json`, `legs_sells.json` | the weight bought and sold in each period |
| `max_participation.json` | the largest share of a name's daily volume traded in each period, at `capital_usd` |
| `trial_count.json` | how many configurations were tried |
| `exclusions.json` | what was left out or could not be matched, with counts and reasons |
| `run.json` | digests of the spec, panel and other files; cut ids; cost and weight conventions; `unresolved_delistings` |
| `run_settings.json` | capital, model, entry fraction, decision sessions, label counts, corrections applied and skipped; with a `forecast_source`, which files were used |
| `forecasts.jsonl` | the forecast file of every decision session, one per line: `{content, name, sha256}` |
| `risk_controls.json` | only with `limits`, `envelope` or `guard`: what they did in each period |

Before you trust a result, look in `exclusions.json` at:

- `labels`: outcomes that could not be computed. Above `max_excluded_label_share`, the run is
  refused (`excluded_label_share_exceeded`). Do not raise the limit after seeing a result.
- `final_returns` and `final_returns_unmatched`: ended names with no usable final return.
- `held_without_final_return`: names still held at the end whose prices stopped. They are carried at
  their last price, at a return of 0, which can flatter the result. `unresolved_delistings` in
  `run.json` gives the number of such holdings, the periods affected, their share of all periods
  and the largest weight carried. Above `max_unresolved_delisting_share`, the run is refused
  (`unresolved_delisting_share_exceeded`) and writes nothing. The share counts periods, not weight:
  such a name can never be sold, so one that ends early affects almost every period. Settle it in
  the security master's review queue; do not raise the limit after seeing a result.
- `tape_issues`: price steps that are known to be incomplete.

Also check `corrections.skipped_symbols`, and `corrections.outside_lifecycles` (corrections dated on a
day none of the symbol's price histories covers), in `run_settings.json`.

With a `security-types.json`, `universe` in `run_settings.json` records the rule, the weighting and how
many names it left out on the decision sessions, by type. Without that entry, no filter ran.

**Timing.** A forecast made after session *t* trades at the open of *t+1*. A period's return is what
the book held from the previous open earned up to this one, before it trades.

## 5. Build the stage image

The integrator builds the image, from the repository root. There is no default base. Use an official
Python 3.12 image on Debian bookworm, and pin it by its linux/amd64 digest, without the tag:

```sh
docker buildx imagetools inspect <tag>
docker build --platform linux/amd64 -f workloads/trading-strategy/Dockerfile \
  --build-arg STRATEGY_PYTHON_BASE=<repo>@sha256:<digest> .
```

Record the image digest, the base digest and the commit. The image holds no data and needs no
network to run. For a check outside a campaign:

```sh
docker run --rm --network none --tmpfs /tmp \
  -v "$PWD/inputs:/inputs:ro" -v "$PWD/outputs:/outputs" <image>@sha256:<digest>
```

It runs as user 65532, which must be able to read the inputs and write the outputs directory. It has
`run` behaviour only: no `check`, no score, and none of the adapters' optional packages. See the
recipe's README, `workloads/trading-strategy/README.md` (a source-tree file, not installed with the
docs).

## 6. Lock the plan, create the program and run the campaign

**Plan.** Lock it before the run and set, among its usual terms:

- `scoring.gate_output`: `periods.json`, exactly as the campaign stage declares that output, and
  `scoring.gate_stage`: the stage's key.
- `scoring.bps_per_turn`: **20** for 10 bps per side. Turnover is half of buys plus sells, so one
  turn is a buy and a sell. `run.json` records the right value as `bps_per_turn`. Locking 10 would
  charge half the cost.
- `scoring.periods_per_year`: 252, and `scoring.evidence_class`: `replay` or `revised`.
- The spec digest that `check` prints.

Leave out the terms core records but does not enforce. With any of them, the plan locks but later
steps are refused (`scoring_terms_not_enforced` or `plan_terms_not_enforced`): `scoring.cost`,
`stress`, `capacity`, `min_dsr_probability`, `effective_trials` and `concentration`;
`data_contract`; `error_budget_allocation`; and `sealed_holdout.gate_card`.

**Program.** Creating a program and enrolling an experiment have no command. Use the API as the owner.
Each write needs its own `Idempotency-Key`; reuse a key only to retry the same request.

```sh
curl -sS -X POST "$TESSERA_URL/attempt-programs" -H @owner.header \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: <key-1>' \
  -d '{"name": "strategy baseline", "module_id": "tessera.trading"}'

curl -sS -X POST "$TESSERA_URL/attempt-programs/<program-id>/experiments" -H @owner.header \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: <key-2>' \
  -d '{"experiment_id": "<rexp-id>"}'
```

`owner.header` is the owner credential that `tessera init` writes. Keep it private. Without `slices`,
the program gets the standard budget of 10% over six tests. Enrolment is permanent.

**Campaign.** Submit it as in [campaigns](campaigns.md), on the local CPU provider. The ridge baseline
needs no GPU. Licensed data must stay on trusted hosts.

- With several inputs, each is mounted at `/inputs/<name>/`. Name the security master's input
  `security-master`, and pass the spec by path, for example `--spec /inputs/spec/strategy-spec.json`.
  With one input only, the files are at `/inputs/` itself and no cut would be found.
- Declare every file in the table of section 4: the worker refuses outputs that hold an undeclared
  file. There are nine, however many sessions the run has, and `risk_controls.json` is a tenth only
  with `limits`, `envelope` or `guard`. External forecasts are an input named `forecasts`.
  Two files grow with sessions times names, so set their `max_bytes` to fit. `forecasts.jsonl` is
  about 0.5 MB for 145 sessions of 16 names. `risk_controls.json` is smaller: short synthetic runs of
  16 names wrote 0.1 to 1.3 KB per session, depending on what is set and how often it acts. Allowing
  0.5 KB per session and name leaves room.
- **The scored stage must cover every test year of the plan.** A score takes one stage's output, and
  this package does not join the `periods.json` of several stages. The runner already refits at each
  session, so one stage can cover the whole range. Joining files by hand gives bytes no stage wrote,
  which core refuses (`score_output_unbound`).

## 7. Score

1. Collect the scored stage's outputs into one directory, unchanged. `score` needs both
   `periods.json` and `run.json`.
2. Check them, and compare the digest of `periods.json` with the one in the campaign receipt:

   ```sh
   tessera trading strategy --state-dir <state> check --outputs outputs
   ```

3. Score them:

   ```sh
   tessera trading strategy --state-dir <state> score --outputs outputs \
     --program-id rprog_<32 hex> --campaign-id <campaign-id> --owner-header owner.header
   ```

4. Read the score back with `tessera ledger scores <program-id>`.

The command first checks that `periods.json` is the file `run.json` names. It then calls
`POST /attempt-programs/{id}/scores/compute`, and records exactly that result with
`POST /attempt-programs/{id}/scores`. It prints the score id, both digests, the number of trials
counted and the result.

- `--control-url` defaults to `http://127.0.0.1:8765` and must be a local (loopback) address, so run
  this on the control host. The header file must be owned by you and readable only by you.
- The command prints its idempotency key. Pass it back with `--idempotency-key` only to retry the
  identical request.
- **Do not retry blindly.** Core records each gate compute, refused ones too once it has read the
  plan. After `control_outcome_unknown`, read the program's scores first: the score may be there.
- Cost, seed and the other terms come from the plan, not from the command.
- **The command does not send `trial_count.json`** or any evidence series. If the plan sets
  `scoring.declarations` or `scoring.criteria`, core refuses the request, and you must call the two
  API routes yourself with those files added. If it does not, the declared number of trials does
  **not** reach the score, so write it down beside the result.

| Refusal | Usual cause |
|---|---|
| `score_output_unbound` | the local files are changed or mixed up, the periods are not the scored stage's output, or the campaign did not succeed |
| `score_stage_partial` | the stage does not cover every test year of the plan |
| `score_declaration_missing`, `score_evidence_missing` | the plan asks for files the command does not send |
| `score_pinned_input_missing` | a gate stage ran without a file the plan pins |
| `score_result_changed` | the result changed between compute and record; find out why before trying again |
| `owner_header_invalid`, `control_unreachable` | the header file or the connection; see above |

Keep with the score, in the private record: the spec digest, panel digest, cut ids, image digest,
exclusion counts and number of configurations tried.

## What a score means today

Several checks do not apply until plan enforcement accepts the full set of gate terms:

| Applied now | Not applied yet |
|---|---|
| the plan's flat `bps_per_turn` on the reported turnover | the cost contract, which checks turnover against the buys and sells |
| the plan's kill threshold | cost stress |
| the check that the scored bytes are the stage's output | the capacity limit |
| | the minimum deflated-Sharpe probability |

- Call it "a walk-forward baseline". **Never quote it as a gate result**, whatever its size.
- The flat cost is the only cost charged. Market impact and borrowing are not modelled.
- The run already writes the cost legs, participation and trial count, so the same outputs can be
  scored again under a plan with the full terms.
- **Do not open the holdout.** Three problems with it are still open: the stage reports its own
  holdout statistic, a missing frozen-code input is not refused, and the single opening can be spent
  on a strategy that has already failed.

## Adapters

These are Python functions in `tessera_trading_strategy`. Each needs an optional package, imported
only when used. None sends anything anywhere.

| Module | Main functions | Use | Limits |
|---|---|---|---|
| `evaluation_adapter` | `evaluation_rows`, `dollar_volume_views` | performance views over the scored names | There is no point-in-time market cap, so weights use trailing 20-session dollar volume. Show each view's `title`: its fixed id says "value_weighted", which is not true here. The view without illiquid names uses the same number, so it is not an independent check |
| `stress_adapter`, `guards` | `stress_tape`, `stress_engine` | faults such as stale data, a missing price or runaway trading, on the real book | You must set `max_input_age_sessions` and `max_period_turnover`. A breach stops all trading until a new switch is made. Forecasts are the recorded ones, so a fault does not reach the model. A final price of 0 is refused |
| `resampled_replay` | `replay_tape_from_panel`, `run_resampled_replay` | does the result survive when the history is rearranged in blocks? Flags `fragile` or `overfit` | You supply a forecaster that works from the opens alone; the ridge model of `run` does not. Not a gate verdict. See [Real versus resampled replay](trading-module-v1.md#real-versus-resampled-replay) |
| `snapshot_adapter` | `freeze_rows`, `margin_periods`, `gap_periods`, `run_margin_proposal`, `run_exploitation_gap` | freeze what was known at a time; compare planned with held weights | Only numbers can be frozen. You supply predicted returns and disagreement: rank scores are not returns |
| `trial_export` | `write_trial_export` | write a replay ledger's count of settings tried beside `periods.json` | It submits nothing. A plan must declare the count for it to matter. With `replace=True`, `run.json` changes and no longer has the digest the run printed. Files changed after the stage ended are not its outputs, so core will not accept them for that campaign |

## Paper trading

This simulates approved plans. No order is sent anywhere. The commands need the optional
`tessera-trading-tournament` package and print JSON; save what `execute` prints.

| Command | What it does |
|---|---|
| `paper authorise` | checks the kill switch, the cap, and the model's gate score and holdout claim in core's records |
| `paper execute` | makes the same checks again, then fills the plan at the next session's open |
| `paper monitor` | reads saved executions, oldest first, and answers `continue` or `rollback`; it stops nothing itself |
| `paper day` | runs one whole day, from the cut to the reconciled fill; see [below](#one-paper-day-in-one-command) |
| `paper abandon-day` | gives up a committed day that cannot finish; see [below](#an-unfinished-day) |

- **It refuses this strategy for now.** `authorise`, `execute` and `day` need a passed gate score and a
  holdout claim scored `pass` under the same locked plan. The holdout must stay sealed (see above),
  so there is no such claim. Do not open it to try paper trading.
- `--forecast-session` is the session the forecast was made for, **not** the fill session. The book's
  own plan is dated by its fill session; the command checks that the two match.
- The cap comes only from `--operator-config`, a JSON file with exactly `capital_cap` and
  `kill_switch_file`. A plan that names a cap is refused (`capital_cap_not_operator`).
- `--tape` is the backtest's adjusted open tape, saved with `paper_adapter.write_open_tape`; no
  command writes it yet. Positions are in tape units, not shares.
- Start with `--cash`, then pass each saved output to the next step with `--previous`. If the tape was
  rebuilt with other values, the step is refused (`tape_rebased`).
- A held name that was delisted has no open price, so the step is refused (`price_missing`).
- The evidence class `live` is refused (`live_evidence_refused`).

### One paper day in one command

`paper day` runs one decision session of a [tournament season](trading-module-v1.md#what-ships) and
records it:

```sh
tessera trading strategy --state-dir <state> paper day \
  --season s1 --contestant <contestant-id> --session 2022-03-11 \
  --inputs inputs --guard guard.json --cash 100000 --notional 120000 \
  --model-version model.json --operator-config operator.json --owner-header owner.header
```

Register the season and the contestant first, and start the season, with `tessera trading tournament
season`. The stages always run in this order:

| Stage | What it does |
|---|---|
| `freeze` | checks every row of the cuts, and seals the prices known at the decision under one digest |
| `forecast` | fits the model on what was known by then, and ranks the names |
| `commit` | rehearses the later stages in memory, then commits the forecast to the season ledger, before the day's cutoff |
| `plan` | the book's planner makes the plan, from the book the day before left |
| `guard` | the book's risk guard cuts the plan to the limits in `--guard`; what is left is what trades |
| `paper_fill` | checks the kill switch, the cap and the gate records, then simulates the fill at the next open |
| `reconcile` | rebuilds positions, cost and cash from the orders, and compares them with the fill and the plan |

- **This replays recorded data. It is not a commitment made before the outcome.** The cut must
  already hold the next session's open, so the outcome could be known when the forecast is committed.
  Every record says so (`"data_timing": "recorded"`). The season's cutoffs are judged by the clock of
  the host, whatever the date of the session.
- `--session` is the session that decides, and must be a trading date of the season.
- `--notional` is the most the book may hold that day, in dollars. **Leave headroom above the book's
  value**, as the example does: with `--notional` equal to `--cash`, the first gain makes the next day
  too large. Before the commit, the book is valued at the fill's opens, times `max_gross` if there is
  one. More than `--notional` is refused with `notional_understated`, and more than the operator's cap
  with `capital_cap_exceeded`. Nothing is recorded then, so raise the limit and run the day again.
  `--notional` may differ from day to day.
- `--guard` is a JSON object of the book's guard limits, such as
  `{"max_position_weight": 0.05, "max_gross": 0.95}`. `{}` asks for no limits. `wind_down` is a list
  of fractions that ends at 0.
- `--cash` is what the **first** day started with. Give the same value every day: later days take
  their book from the last recorded day. Run days in order (`day_out_of_order`). The spec, the guard
  limits and the cash cannot change between a contestant's days (`settings_changed`); register a new
  contestant for new settings.
- **Output.** The command prints the day's record, which is also the file
  `paper-days/<contestant-id>/<session>.json` beside the season's ledger. It is canonical JSON and
  holds no wall-clock time.
- **Running it again** prints the same bytes and writes nothing. If the inputs differ, the day is
  refused (`day_inputs_changed`) and never overwritten. The operator config may change.
- **A changed file** beside the ledger, or one of another contestant or season, is refused
  (`day_record_damaged`).
- **A missed cutoff** exits 2 with `missed_cutoff`. Unlike `tournament commit`, it leaves no row in
  the ledger, and no file.
- **A failure before the commit leaves nothing.** What the later stages would refuse is refused
  there too. For a failure after it, see [an unfinished day](#an-unfinished-day).
- **One run at a time.** A contestant's days run one after another; a second run waits for the first.
- **Paper only.** No order is sent anywhere. `--mode` accepts only `paper`: `live` is refused with
  `live_mode_not_available`, `shadow_live` with `paper_mode_required`, and anything else, such as a
  broker's name, with `execution_mode_unknown`. Without the optional `tessera-trading-execution`
  package they are all refused with `paper_mode_required`.
- **The season's universe must hold every name the day forecasts.** One name outside it refuses the
  day before anything is written (`universe_mismatch`). The strategy picks its names anew each
  session, by trailing dollar volume, so pin every name it may pick during the season. A pinned name
  without a forecast is allowed, but lowers the day's coverage, which the tournament's eligibility
  is judged on.
- **A day without trades is still a day.** When the book is all cash and the guard or the planner
  leaves nothing to buy, the forecast is committed and the day is recorded with no orders and the
  same cash. This goes on after a `wind_down` that ended: it does not start again by itself, and its
  limits cannot change, so register a new contestant to trade again. A `max_drawdown` breach under
  the `hold` fallback also lasts once the book is empty, because cash does not win the loss back.
- **A held name without an open at the fill** refuses the day before anything is written
  (`fill_open_missing`). A one-day halt costs only that day: the next one starts from the same book.
- **A held name that never opens again, such as after a delisting, ends the contestant.** It stays in
  the book, so every later day is refused with `fill_open_missing`. `paper abandon-day` cannot help,
  because nothing was committed. Register a new contestant, whose settings file must differ from the
  old one's, and start it with `--cash`. The season's days so far count against its eligibility.

In Python, `tessera_trading_strategy.run_paper_day` takes a `PaperDayRequest`, the open season ledger
and the gate records. Its result has the status `completed`, `already_recorded` or `missed_cutoff`;
every other reason not to run is raised with its code. `abandon_paper_day` gives up a day.

#### An unfinished day

A day that fails after its commit, such as by a crash or a thrown kill switch, has a forecast in the
ledger but no day file. `<session>.pending.json` beside the day files holds its inputs.

- **Run the same command again** to finish it, even after the cutoff. It takes up the committed
  forecast. Another forecast, or any other input, is refused (`day_inputs_changed`).
- **Later days wait for it** (`previous_day_unfinished`), because they start from its book.
- **If it can never finish**, for example because its inputs are lost or the day was voided, give it
  up:

```sh
tessera trading strategy --state-dir <state> paper abandon-day \
  --season s1 --contestant <contestant-id> --session 2022-03-11 --reason "the cut was lost"
```

This writes `<session>.abandoned.json` with the reason, and cannot be taken back: the day is refused
from then on (`day_abandoned`). The book stays as the day before left it. The forecast stays in the
ledger and is scored as usual, and the record of every later day lists the day under
`abandoned_days`. Only a committed day without a day file can be abandoned (`day_not_committed`,
`day_already_recorded`).

## Known limits

- **The stress command does not test this strategy.** `tessera trading stress run` uses its own small
  reference engine, which still trades at the close. Use `stress_adapter` for the real book.
- **Early-close days.** A session normally decides four hours after its close: 20:00 New York, or
  17:00 after an early close. The vendor stamps daily rows 20:00 every day, so an early-close session
  whose prices arrive between the two decides at 20:00. This is still before the next open.
- **Unusable corporate actions.** An event that cannot be turned into a return, such as a dividend in
  another currency, refuses the whole run (`unusable_corporate_action`), even for a name outside the
  universe. `run` has no option to skip it: fix the data or leave the name out of the cut. A spin-off
  whose value is unknown does not stop the run; it is listed under `tape_issues`.
- **Purging, not the plan's embargo.** Each session's model learns only from labels already known at
  its decision time (`label_known_at`), which removes overlapping labels. The run does not read the
  plan's split lock, so the lock's `embargo_sessions` is not applied.
- **Names in `needs_review`.** Once its prices end, such a name cannot be bought. Before that it can
  be, even if the delisting was already announced: the final returns do not say when a delisting
  became known, and leaving the name out earlier would use later knowledge.
- **Halts.** A label whose entry or exit open is missing is excluded and counted. A dividend dated
  inside a halt (`dividend_inside_halt`) is not accepted by the panel's returns, so affected features
  or labels are left out and listed. The price series used for trading does carry it to the next open.
- **Corrections** for a symbol that is not in the cuts are skipped and counted. One that cannot be
  matched to a single listing is refused (`unmapped_correction_symbol`).
- **Missing sessions.** Every exchange session in the range needs a daily close known by its decision
  time, or the run is refused (`session_without_rows`).
- **Fills are idealised.** Every order fills in full at the open. Participation is
  reported, and limited only by `limits.max_participation`.

## What is never uploaded

- Vendor rows, cuts, the security master's logs, forecasts, the returns file and every other run
  output, and the score all stay in the private experiments repository and `trading-lab`.
- **Nothing from a real-data run is published to GitHub**: not in a commit, issue, pull request,
  release note, log or screenshot. This includes the score itself.
- Real inputs and outputs stay on trusted hosts. Do not send them to a rented or shared provider.
- The returns go only to your own private control instance, in the scoring request.
- This repository may hold the code, the image recipe, this runbook and synthetic test data. Never
  add data, results or credentials to the image.
