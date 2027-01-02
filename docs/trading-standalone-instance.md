# A standalone Trading instance

A separate Tessera control instance that runs core plus the optional Trading module and
nothing else: no Salad provider and no other optional distribution. **Since the trading module
merged into main, its schemas are 99 (research-module state) and 100 (platform storage). An
instance created from the pre-merge branch used different numbers and cannot be migrated
across the merge.** Pin the
instance to one commit for a whole season (see [Pin one commit](#pin-one-commit-for-a-season-not-verified-by-the-test)).

Sections marked **(verified)** are checked by `tests/test_trading_standalone_instance.py`;
sections and commands marked **(not verified by the test)** are operator steps the test does
not run. The test starts a fresh interpreter holding only core's `src`,
`packages/tessera-trading/src` and third-party libraries (every other optional distribution is
blocked) and drives a new state directory through the HTTP API. Run it by name:

```sh
.venv/bin/python -m pytest -p no:cacheprovider -q tests/test_trading_standalone_instance.py
```

A plan's `trading` extension is validated against the installed Trading package before the
module is enabled (validation only; ADR 0194 section 1), so a fresh instance locks its plan
first and then enables the module against it.

## 1. Install core and Trading from one commit (not verified by the test)

There is no Trading extra on `tessera-control`, by design: core has no dependency on Trading,
and a path-based extra cannot be installed from an index. Install each distribution
explicitly from a checkout at the pinned commit, into a new virtual environment:

```sh
git clone <repository-url> tessera && cd tessera
git checkout <season-commit>
python3.11 -m venv /absolute/path/to/tessera-env
/absolute/path/to/tessera-env/bin/pip install .
/absolute/path/to/tessera-env/bin/pip install ./packages/tessera-trading
```

Install nothing else. In particular do not install `tessera-trading-historicaldata`,
`tessera-trading-securitymaster`, a connector package or a storage plugin unless the season
needs it; the test blocks all of them. Do not install the `salad` extra.

The test does not run `pip` or these commands. It reproduces what the install writes: a `dist-info` whose
`entry_points.txt` is built from `packages/tessera-trading/pyproject.toml`, so
`importlib.metadata` discovers the module the way it does after a real install.

## 2. Settings that are part of the instance (partly verified)

- **`TESSERA_TRADING_PLUGINS`.** Leave it unset (or set it to anything other than `off`, `0`,
  `false`, `no`, `disabled`). Set to one of those it stops core loading any Trading plugin at
  all; see [Trading module v1](trading-module-v1.md#optional-install-enable-disable). It is read
  at start.
- **Licensed-data guards.** They are always on. No setting, flag or environment variable turns them
  off. Only an owner-approved licence policy admits rented compute
  ([Platform storage](platform-storage.md#licence-policies)).
  Without one, a stage that sends a licensed-labelled input to a shared or unregistered provider is
  refused with `licensed_input_refused` (verified for an unregistered one, see step 6).
- **No Salad provider.** In a served instance the built-in remote provider is registered and,
  with no `salad_profiles` in the operator's provider file, refuses every stage sent to it; the
  test checks the example file and the in-process registry only, not a served instance. The
  example [`examples/trading-standalone.operator.example.json`](examples/trading-standalone.operator.example.json)
  has one operator-owned worker provider (`local_docker`) and no `salad_profiles`, Salad
  setting or plugin section; the test loads it with the providers file loader and model
  and checks that (verified). Replace `<worker-principal-id>` with the enrolled worker principal
  ([campaign providers](campaign-providers.md#self-hosted-provider)) and keep the file owner-only
  (`0600`).
- **Resources for larger stages (not verified by the test).** These are operator settings, never plan settings:
  - in the poller config (`tessera.worker.development-poll.v1`) of the worker that serves
    `local-docker`: `memory_bytes`, `scratch_bytes` and `max_scratch_bytes`;
  - in the provider file's `local_docker` entry: `max_scratch_bytes` (and `worker_slots`).
    Keep it equal to the poller's `max_scratch_bytes`.

  Ranges and how they interact are in
  [campaign providers](campaign-providers.md#self-hosted-provider). The example's
  `max_scratch_bytes` (256 MiB) is a placeholder; size it to the host.

## 3. Create and migrate; confirm the starting state (verified)

```sh
umask 077
/absolute/path/to/tessera-env/bin/tessera init --state-dir /private/path/trading-state
/absolute/path/to/tessera-env/bin/tessera migrate --state-dir /private/path/trading-state
/absolute/path/to/tessera-env/bin/tessera serve --state-dir /private/path/trading-state \
  --port 8765 --campaign-providers /private/path/trading.operator.json
```

The test creates and migrates its state directory through the test fixture, not these
commands. It checks, on the new state directory: the schema is at the latest version; the only
discovered research module is `tessera.trading`, not broken and not enabled; and no provider
whose id contains `salad` is registered.

To confirm the same on a running instance, use the existing read commands (not verified by
the test):

- `tessera modules list` and `tessera modules show tessera.trading` (or `GET /modules`,
  `GET /modules/tessera.trading`): the module is discovered and its enabled state.
- `tessera providers list --file /private/path/trading.operator.json`: the provider file's
  entries; there is no Salad section.
- `tessera admin provider-trust show` (or `GET /admin/provider-trust`): which providers may
  receive which data classes and licence labels ([provider trust](provider-trust.md)).

There is no read command for the licensed-data guards because there is no switch to read.

## Onboard data before any plan (verified)

Optional, between steps 3 and 4: load and inspect vendor data before there is a plan to lock.
Enable the module for data only and approve it as the owner:

```
POST /modules/tessera.trading/enable      {"config": {"mode": "data_only"}}
tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
```

1. Put the vendor folder on the control host and name it as `local_root` for
   `trading.historicaldata.archive` and `trading.secmaster.vendor` in `research-data.json`.
2. Check it: `tessera trading historicaldata-status <folder> --state-dir <state>`.
   `symbols_csv.present: false` means a partial sample, even when `state` is `ok`.
3. Ingest the bars (`POST /data/ingests`, then run it as the owner).
4. Build the security master: `tessera trading secmaster --state-dir <state> build --vendor`,
   with `--symbols-optional` when there is no `symbols.csv` (and `--no-manifest` when the price
   folder has no manifest). Read `secmaster status` and `secmaster review list`; see
   [partial vendor samples](trading-security-master.md#partial-vendor-samples-and-confidence).

In this mode everything that reads a plan is refused: campaigns pinned to the module
(`required_check_failed`), gate scores (`scoring_terms_missing`), pinned gate inputs and fold
cuts. Windows sealed by plans that are already locked stay sealed.

Then lock a plan (step 4) and switch: `POST /modules/tessera.trading/configure` with
`{"config": {"experiment_ref": "rexp_<id>@<digest>"}}`, approved the same way. The checks are
those of step 5, and the config digest changes. Read what you need from the vendor's defect
report first: once a plan seals these connectors' days, reads are clamped to before the window.
Tests: `tests/test_trading_data_only.py`.

## 4. Lock a plan (verified)

Lock a plan as the owner: `POST /experiments` with a `trading` extension (status `LOCKED`, a
pinned delisting-policy digest) and machine-readable `kill_conditions`, then
`POST /experiments/versions/{id}/lock` with the `expected_content_digest`. The extension is
validated against the installed module; the module stays not enabled. An `EXAMPLE` or `DRAFT`
extension can also be locked as an experiment, but step 5 refuses it.

## 5. Enable the module (verified)

Propose the enable with the locked plan as the module config and approve it as the owner, as
in [Trading module v1](trading-module-v1.md#optional-install-enable-disable):

```
POST /modules/tessera.trading/enable      {"config": {"experiment_ref": "rexp_<id>@<digest>"}}
tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
```

Then activate it on the project whose campaigns will pin it, with
`POST /projects/<project_id>/modules/tessera.trading/activate`
([choose modules for a project](research-modules.md#choose-modules-for-a-project)).

Enabling against an `EXAMPLE` or `DRAFT` plan is refused with `module_config_refused`; the
detail names the module's reason, `config_refused:plan_status_example` or
`config_refused:plan_status_not_locked`.

## 6. Run a campaign on the local worker (verified in-process)

The test submits (through the campaign store, not the CLI) a campaign pinned to the module (`module_id`, `module_digest`,
`config_digest`) with the plan and a gate experiment, one gate stage per plan test year, each
with that year's split lock and the plan's pinned delisting-policy file delivered as a stage
input. It runs the campaign to a terminal receipt with the test suite's in-process worker
harness and writes split locks directly, so this page gives no operator command for those two
parts (not verified as operator steps).

Refusals at submit (verified):

- a gate stage with an `-experimental` input (for example a `secmaster-experimental` cut) is
  refused with `experimental_input_refused`;
- a stage with a licensed-labelled input placed on the provider id `salad`, which this instance
  does not register, is refused with `licensed_input_refused`. The test calls the input check
  that submit, approve and the runner's reserve share directly, because a spec that names
  `salad` for a local-docker stage already fails spec validation;
- the plan's pinned `sealed_holdout.snapshot` as an input of any stage is refused with
  `plan_sealed_input_refused`, and a final stage declaring it as its holdout is refused with
  `holdout_claim_not_planned` because the test's plan sets no `sealed_holdout.claim_scope`.

The test also runs a two-year walk-forward with dated training and test cuts, scores its
aggregating stage and checks two refusals: one fold's returns posted as the gate score
(`score_stage_not_planned`) and a fold stage given the other fold's test cut as an ordinary
input (`as_of_after_fold_train_end`) (verified).

## 7. Record a gate score bound to the receipt (verified)

`POST /attempt-programs/{program}/scores` with only `periods` and `campaign_id`. The stored
score carries the receipt digest, its binding carries the plan's id and content digest
([shown to the instance owner only](trading-read-surfaces.md#private-plan-references)), and
it uses the plan's scoring terms. Refusals (verified):

- returns that differ from the campaign's own output: `score_output_unbound`;
- a `bps_per_turn` other than the plan's: `score_terms_differ_from_plan`;
- a campaign whose gate stages ran without the plan's pinned delisting-policy input:
  `score_pinned_input_missing`.

## Pin one commit for a season (not verified by the test)

An instance stays on one commit for a whole season. Install from `<season-commit>` only, do not
upgrade mid-season, and record the commit with the season's results. A gate-path fix that lands
after the season commit is chosen is not in that season; adopting it means a new instance and
a new season.
