# Trading module v1 (research and backtest only)

The Trading module is an optional research module (ADR 0192). v1 is **research and
backtest only: it places no live orders and ships no broker connector.** It adds no
money-moving path. The module itself has no paper-trading engine. The separate, optional
`tessera-trading-tournament` package keeps a forward tournament record and simulates paper
execution; it sends nothing anywhere and refuses live capital actions
(`live_mode_not_available`). The optional `tessera-trading-execution` package simulates orders and
fills in more detail, under the same refusal ([paper execution](trading-paper-execution.md)).
`tessera trading strategy paper day` runs one whole paper day over recorded data, from the data cut
to the reconciled fill, records it once, and refuses every mode but paper
([one paper day](trading-strategy-runbook.md#one-paper-day-in-one-command)).

## What ships

| Piece | Where |
|---|---|
| Research modules, manifest v2 | core (ADR 0192) |
| Experiments, attempt ledger, `tessera_stats` | core and `packages/` (ADR 0194, 0341) |
| Connector kit, dated rows, data API | core (ADR 0199) |
| Plan experiment format and split policy (the module) | `packages/tessera-trading` |
| Purged walk-forward, as-of and leakage checks, score binding, sealed-holdout checks | core (`research_split_checks`, `availability`, `score_terms`) |
| HistoricalData.net wrappers and archive layout | `packages/tessera-trading-historicaldata` |
| Security master (**experimental**, gated; see below) | `packages/tessera-trading-securitymaster` |
| Point-in-time panel, universe, labels, synthetic panels | `packages/tessera-trading-panel` |
| Filing event features by form and 8-K item, point in time | `packages/tessera-trading-events` |
| Forecast records, baselines, volatility head, adaptive ranges, surprise log, lookahead guards | `packages/tessera-trading-forecast` |
| Book policy engine: plans, costs, limits, simulated replay | `packages/tessera-trading-book` |
| Multi-period policy planner and rebalance runner, dry-run or paper only | `packages/tessera-trading-policy` |
| Forward tournament record and paper-execution boundary | `packages/tessera-trading-tournament` |
| Evaluation views, factor controls, relative skill, probabilistic scorecard | `packages/tessera-trading-evaluation` |
| Policy stress, fault injection, fragility checks | `packages/tessera-trading-stress` |
| As-of snapshots, delay replay, change attribution | `packages/tessera-trading-snapshot` |
| Walk-forward replay gate, monitor calibration | `packages/tessera-trading-replay` |
| End-to-end strategy workflow and stage image recipe | `packages/tessera-trading-strategy` |
| Training/serving parity check | `packages/tessera-trading-parity` |
| Synthetic planted-shift elimination benchmark | `packages/tessera-trading-shiftbench` |
| Timing scorecard and persistence objective diagnostics, with a synthetic-only LightGBM arm | `packages/tessera-trading-diagnostics`, `workloads/trading-diagnostics-lightgbm` |
| Point-in-time market state and regime-overlap diagnostics | `packages/tessera-trading-marketstate` |
| Point-in-time name descriptors and their coverage | `packages/tessera-trading-descriptors` |
| Market model skeleton: shape, input alignment, data gate (synthetic only) | `packages/tessera-trading-marketmodel`, `workloads/trading-marketmodel` |
| Simulated order execution, risk limits, reconciled ledger | `packages/tessera-trading-execution` |
| Pluggable research-data storage, R2 provider | core, `packages/tessera-storage-cloudflare-r2` |
| Platform storage, licensed-data guards | core (ADR 0245) |

## Optional: install, enable, disable

Trading is optional at three levels. Core never imports a Trading package, has no dependency
on one, and installs, migrates, starts and passes its tests without them.

1. **Not installed (the default).** A plain `tessera-control` install has no Trading route,
   tool, command or connector, and nothing Trading is imported. The Trading code is separate
   distributions under `packages/`.
2. **Installed, not enabled.** Install next to `tessera-control`, then restart the control
   plane and the MCP server (entry points are read at start):

   ```
   pip install ./packages/tessera-trading                    # the module: format, split policy, checks
   pip install ./packages/tessera-trading-historicaldata     # optional: vendor-file wrappers
   pip install ./packages/tessera-trading-securitymaster     # optional, EXPERIMENTAL
   pip install ./packages/tessera-trading-panel              # optional: point-in-time panel and labels
   pip install ./packages/tessera-trading-events             # optional: filing event features
   pip install ./packages/tessera-trading-forecast           # optional: forecast records and baselines
   pip install ./packages/tessera-trading-book               # optional: book policy engine
   pip install ./packages/tessera-trading-tournament         # optional: forward tournament, paper only
   pip install ./packages/tessera-trading-evaluation         # optional: evaluation views
   pip install ./packages/tessera-trading-stress             # optional: policy stress
   pip install ./packages/tessera-trading-snapshot           # optional: as-of snapshots
   pip install ./packages/tessera-trading-replay             # optional: walk-forward replay gate
   pip install ./packages/tessera-trading-strategy           # optional: end-to-end strategy glue
   pip install ./packages/tessera-trading-parity             # optional: training/serving parity check
   pip install ./packages/tessera-trading-shiftbench         # optional: synthetic planted-shift screen
   pip install ./packages/tessera-trading-diagnostics        # optional: timing and persistence diagnostics
   pip install ./packages/tessera-trading-marketstate        # optional: market state and regime overlap
   pip install ./packages/tessera-connector-edgar ./packages/tessera-trading-descriptors  # optional: name descriptors
   pip install ./packages/tessera-trading-marketmodel        # optional: market model skeleton, synthetic only
   pip install ./packages/tessera-trading-execution          # optional: simulated order execution
   ```

   Installing only makes the module discoverable. Its connectors are not listed, every Trading
   route and `tessera trading ...` command refuses with `trading_module_disabled`, and its tool
   sets register nothing.
3. **Enabled on an instance.** The state is the instance's own config, in its database. Lock
   a plan experiment first (ADR 0194), then propose the enable with that experiment as the
   module config, and the owner approves it:

   ```
   POST /modules/tessera.trading/enable      {"config": {"experiment_ref": "rexp_<id>@<digest>"}}
   tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
   ```

   The plan's sealed holdout must be sealed before the lock the enable names: propose,
   approval and every activation refuse a LOCKED plan whose `sealed_holdout.snapshot` is null
   (`config_refused:plan_holdout_not_sealed`), unless the plan states
   `sealed_holdout.seal_waiver` (a reason; it excludes `snapshot` and seals nothing). The plan
   itself still validates without either, so stored plans parse; a plan without the waiver
   keeps its digest. Test: `tests/test_trading_lock_requires_seal.py`.

   An instance with no locked plan yet can be enabled for data only, with
   `{"config": {"mode": "data_only"}}` and no `experiment_ref`: connectors, ingests and
   security-master builds and reads work, and everything that reads a plan stays refused
   (campaign admission, gate scores, fold cuts, the holdout). Windows sealed by plans that are
   already locked stay sealed. To run research, configure the module with the locked plan's
   `experiment_ref`; the config digest changes, as it does for any new config. See
   [data-only onboarding](trading-standalone-instance.md#onboard-data-before-any-plan-verified).

   Only the instance owner can read `experiment_ref` back from the module and its proposals. Enrolled people, agents and smoke approvers get a
   reduced config marked `config_withheld`, also in the answer to their own proposal. See
   [owner-only module config](trading-api-and-mcp.md#owner-only-module-config), which also says
   [what other records show of the plan](trading-api-and-mcp.md#what-the-module-config-rule-does-not-cover).

   Then activate it on each project whose campaigns pin it (`POST /projects/<project_id>/modules/tessera.trading/activate`);
   other projects refuse them with `module_not_activated_on_project`, and a server where the module is
   disabled refuses them with `module_disabled_on_server`. See
   [choose modules for a project](research-modules.md#choose-modules-for-a-project).

   Disable it the same way (`POST /modules/tessera.trading/disable`, then approve), or remove
   the distribution. Restart so the tool sets and routes follow.

The eight packages from `tessera-trading-panel` to `tessera-trading-replay` are libraries that
each add one `tessera trading` command (`panel`, `forecast`, `book`, `tournament`,
`evaluation`, `stress`, `snapshot`, `replay`), while `tessera-trading-events` is a pure library
that adds no command. They add no connector, API route, agent tool or
control-database table, and do not change what a locked plan enforces. Their results are not gate
verdicts. Install only the ones you use; each package's README describes its inputs and limits.
The panel's returns and labels also need `tessera-trading-historicaldata`. The evaluation package's
probabilistic scorecard also needs `tessera-trading-forecast`, and is a Python function with no
command. It scores forecast files on CRPS, tail CRPS, QLIKE, PIT, interval coverage and co-movement
by target, horizon and size group, beside both fixed references, and counts an outcome that had not
matured at the evaluation time instead of scoring it. See
[its README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-evaluation/README.md#probabilistic-scorecard).

The panel package builds beta-residual labels over one session, or over several with
`build_multi_labels` (default five):

* **Window.** A decision at session *t* is labelled from the open of *t+1* to the open of *t+6*,
  compounding every split and dividend whose ex-date is *t+2* to *t+6*, less beta times the return
  of *t*'s own universe over the same window. Horizon 1 is exactly the one-session label.
* **Maturity.** The label is available at the decision time of *t+6*, or 90 days later under
  `strict_settled`. Until then it is refused (`label_window_open`, `label_events_unsettled`).
* **Delisting.** A name whose last session is in *t+1* to *t+5* is held to its last close and
  compounded with the final return the caller supplies. Without one it is excluded and listed
  (`exit_price_missing`).
* **Streams.** Labels of neighbouring sessions overlap. `split_streams` separates them into five
  streams by session index modulo five; within a stream no two windows overlap.

These longer labels cannot be frozen or corrected yet: `freeze_label`, `freeze_labels` and
`label_correction` refuse them with `label_horizon_unsupported`. Tests: `tests/test_trading_panel_labels_multi.py`.

**Volatility and forecast ranges.** `tessera-trading-forecast` has two functions for use from
Python; neither has a command.

* `har_forecasts` forecasts each name's mean realized variance over the next 1, 5 and 22 sessions
  from its daily, weekly and monthly averages. It uses only variances known at the as-of time, and
  lists every name it cannot forecast with the reason instead of filling gaps.
* `calibrate_ranges` widens or narrows forecast ranges as outcomes arrive, so that the share of
  misses tracks a target. Outcomes not yet known at the as-of time are counted and left out. It
  sets a demotion flag after repeated misses, counted per forecast time however the outcomes
  arrive; nothing acts on the flag by itself.

The range guarantee is a long-run average. It does not hold for a given stock, day or crisis, and
coverage drops for a while after a sudden change. See the
[package README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-forecast/README.md).
Tests: `tests/test_trading_forecast_risk_heads.py` and
`tests/test_trading_forecast_conformal_live.py`.

For a separate instance that runs core and Trading only, with no Salad provider, see
[A standalone Trading instance](trading-standalone-instance.md).

**Off switch for a deployment.** `TESSERA_TRADING_PLUGINS=off` (also `0`, `false`, `no`,
`disabled`) stops core loading any Trading plugin at all, even when installed and enabled:
no route, tool, command or connector. It is read at start; unset it and restart to undo it.

Tests: `tests/test_trading_optional_absent.py` (a fresh interpreter that refuses every
optional distribution creates and migrates the database and builds the app, MCP server and CLI,
with no Trading surface and no import of one) and `tests/test_trading_optional_disabled.py`
(installed but not enabled, the off switch, and a module registered under its real id). The rest
of the suite can be run with the optional distributions blocked:
`TESSERA_TEST_ABSENT_PACKAGES=tessera_trading,tessera_connector_edgar,tessera_connector_fred,tessera_connector_tiingo,tessera_storage_cloudflare_r2`
(tests that need one are skipped, not failed).

Core's research-module governance, experiment, pin, split-check and attempt-ledger tests do not
need Trading at all: they run on a small synthetic module that lives only in the test fixtures
(`tests/synthetic_research_module`, with `tests/synthetic_module_fixture.py`; module id
`tessera.synthetic`). It has the same interface as a domain module and is never shipped
(`test_the_synthetic_module_is_a_test_fixture_and_never_shipped`). The assertions that are about
Trading itself (its vocabulary, experiment ref, split policy, required checks, and a check that
the stand-in keeps Trading's shape) are in `tests/test_trading_module_contract.py`, which skips
when Trading is absent.

## Core hooks for Trading plugins

Core mounts Trading plugins through four entry-point groups, read by
`tessera_control.trading_plugins`:

* `tessera.trading.connectors`: connector classes, listed only while the `trading` module is
  enabled (so a disabled module's connectors are neither runnable nor placeable);
* `tessera.trading.routers`: FastAPI routers, mounted by `create_app`;
* `tessera.trading.mcp_tools`: `register(server, client, actions)`, called when data actions
  are exposed;
* `tessera.trading.cli`: `add_parser(subcommands)`, mounted as `tessera trading ...`.

A router callable can also carry an `owner_decision_source` attribute, an `OwnerDecisionSource`
from `tessera_control.trading_plugins`. Through it the plugin contributes the proposals that wait
for the instance owner, and how to approve or reject them, to the [owner inbox](owner-inbox.md).
The plugin's own authorization and checks apply to each call. The security master uses it; core
names neither that package nor its routes.

Several plugins can contribute. One that fails to load or to list its proposals is reported in the
inbox's `sources_unavailable`, and the others are still listed. Proposal ids must be unique among all
plugins: proposals that share an id are withheld and reported. A plugin without the attribute is
reported as out of date if it has an owner-only `POST` route with `{proposal_id}` in its path; set
`owner_decision_source = None` if such a plugin has nothing for the inbox.

An editable install (`pip install -e`) runs its checkout's current code but keeps the entry points
recorded when it was installed. For an installed, editable `tessera-trading*` distribution, core
therefore takes these four groups from the checkout's `pyproject.toml`, so a control server run
from a checkout serves the same Trading routes, tools and commands as an up-to-date install.
They are read once per process: restart the control plane after updating the checkout. If that file
cannot be read, the installed entry points are used and a warning is logged. A package that is only
present in the checkout, and not installed, still adds nothing. `tests/test_trading_route_parity.py`
checks all 31 read routes this way, with the module disabled and enabled. They include the diagnostics
routes, such as the [policy and change history](trading-api-and-mcp.md#policy-and-change-history), the
[paper positions and exposure](trading-api-and-mcp.md#paper-positions-and-exposure), the
[paper order and execution health](trading-api-and-mcp.md#paper-order-and-execution-health), the
[paper performance and drawdown](trading-api-and-mcp.md#paper-performance-and-drawdown) and the
[paper contestants and promotion readiness](trading-api-and-mcp.md#paper-contestants-and-promotion-readiness).

Plugins use only public interfaces: `ResearchDataStore.authorize(actor, level)`,
`.reads_as_owner(actor)` (whether a read may show owner-only fields; it needs no automation label and
permits no decision, which is what `authorize(actor, "owner")` is for), `.data_config()`, `.storage()`, `.database_path` and `.state_dir`;
`trading_plugins.open_research_data(state_dir)` (that store, for a CLI) and
`locked_plan_extension(database_path)`, `module_instance_config(database_path)` (the approved config,
which a plugin must not return) and `control_state_held(database_path)`;
`trading_plugins.GateRecordReads(state_dir, token)`, which reads a campaign receipt, a recorded
attempt score and a partition's holdout claims with one credential (`.receipt(campaign_id)`,
`.score(program_id, score_id)`, `.claims(project_id, partition_digest)`), checks that credential's
access on every read and writes nothing; `trading_plugins.is_core_refusal(error)`, which tells a
refusal or missing record from a fault; `campaign_receipt_reader.load_receipt` and its
`ReceiptContractError`, the [published receipt contract](campaigns.md#receipt-contract-and-reader);
`sealed_windows.read_ceiling(database_path, connector_ids)`, which every read that opens a
connector log directly must obey;
`migrations.LATEST_SCHEMA_VERSION`, the only name of that module they may use, for the operator
diagnostics; `trading_data_delegation`, which decides a build proposal under an owner-signed rule;
and `ControlClient.research_get` / `.research_post`. `tests/test_plugin_public_surface.py` pins
the core modules a package may import, for every package under `packages/` (found automatically, not
listed). A plugin that fails to
load is skipped and reported by name and error class only. Each plugin refuses with
`trading_module_disabled` until the module is enabled.

## Delisting policy pin (gate path)

A LOCKED plan's `delisting_policy_ref.policy_digest` names one policy file by the sha256 of
its bytes. The file is canonical JSON (sorted keys, compact separators, ASCII, no trailing
newline), so the digest is deterministic.

A gate policy may use **no security-master output**. `tessera_trading.delisting.
PriceOnlyDelistingPolicy` is that format: one `disappearance_return` (between -1 and 0)
applied, from price data alone, to every security whose prices stop at least
`missing_sessions` sessions before the window ends. No reason, deal term or filing is read.
To get the digest to paste into the plan:

```bash
python -m tessera_trading.policy_digest --example > example-policy.json   # EXAMPLE values only
python -m tessera_trading.policy_digest my-policy.json                    # prints the sha256
```

The helper refuses a file that is not canonical (a reformatted file would deliver a different
digest), the all-zero placeholder, the resolver default and the example policy. The
`example-policy` file has placeholder values and must not be pinned; an owner writes their
own policy, which is not part of this repository.

What the gate path refuses:

* a LOCKED plan pinning the all-zero placeholder (`delisting_policy_placeholder`) or the
  security master's built-in `textbook-default` digest
  (`delisting_policy_is_resolver_default`), at propose, approve and every activation;
* a LOCKED plan pinning the digest of the `example-policy` file that `--example` prints
  (`delisting_policy_is_example`), at the same points;
* in the security master, a pin that no owner-approved policy digests to (`policy_unpinned`),
  the built-in default even if approved (`policy_is_resolver_default`; use another
  `policy_id`), and an approval whose stored content no longer digests to its pin
  (`policy_digest_mismatch`); `accept_assumed` comes from the plan only;
* in core, a gate score unless the final attempt of every gate stage succeeded and received
  the pinned file as an input with that sha256 (`score_pinned_input_missing`). Stage code can also call
  `require_pinned_policy(plan, content)`, which refuses bytes that differ from the pin
  (`delisting_policy_digest_mismatch`); core does not run it for the stage.

**Further pinned inputs.** A plan may also set `pinned_inputs`, a map of at most 32 names
(`^[a-z][a-z0-9_]{0,63}$`) to sha256 digests: the feature code, parameters or image manifest
the scored work must receive. The `gate_pinned_inputs` hook returns them beside
`delisting_policy`, and core applies the same check: the final succeeded attempt of every gate
stage, and of every stage feeding a gate stage through a chain of stage inputs, must list each
digest as an input, or the score is refused with `score_pinned_input_missing` naming the stage
and the missing pins. A feeding stage that output a pinned digest is its producer and owes only
the other pins. A plan cannot pin a file for the scored stage alone: an upstream preparation
stage must receive it too. A plan may not use the name `delisting_policy` there (the
`delisting_policy_ref` pins it) or pin the all-zero placeholder. The field is left out of the
dump when unset or empty, so a plan without it keeps its digest. As with the policy file,
this proves delivery, not use.

What it does **not** prove: that the stage's code read or applied the policy. It proves only
that the plan names one owner-chosen policy by digest and that exactly that file was delivered
to every gate stage. Whether the returns honour it rests on the stage code, which the platform
does not inspect.

v1 covers a fixed return after a gap; booking and late endings are plan text. The policy file
says which terminal return applies after how many sessions without a price. Which period the
terminal return is booked in, and how a series that ends inside the last `missing_sessions`
sessions of the data is treated, are not in the file: the plan states them, and the plan
digest covers that text. The caller of `final_return(sessions_missing)` counts the missing
sessions from the last session of the data the stage holds (the plan names that end).

## Sealed holdout snapshot

A plan pins the snapshot cut for its sealed window as `sealed_holdout.snapshot` (snapshot id
and sha256 digest). Core reads the pins through the optional module hook
`plan_sealed_inputs(extension)`; Trading returns the one `sealed_holdout` pin, or nothing when
the plan has none. The rules are in core and name no module:

1. **Sealed from the lock, forever, instance-wide.** Every snapshot pinned by any LOCKED version
   of a plan experiment, current or superseded, is sealed in every project from the moment that
   version is locked. Re-locking the plan without the pin does not unseal it. Proposed and
   rejected versions seal nothing.
2. **Who may read it.** A stage input whose content digest (snapshot digest, artifact sha256)
   equals a sealed digest, or a snapshot input whose id equals a pinned id, is refused unless the
   stage is the authorised holdout stage. The same bytes under another snapshot id, and the
   pinned id at another digest, are both refused. The seal also covers the pinned snapshot's
   files: an input is refused when it is a snapshot whose stored inventory lists the sha256 of
   any non-empty file of a stored sealed snapshot (a composed or re-registered copy, under any
   id and digest), or an artifact or artifact-folder file with that sha256. This holds for a
   holdout stage too: it may name only the exact pinned (snapshot id, digest) as its holdout
   input, and a copy named there is refused with `plan_sealed_input_refused`. A sealed snapshot
   whose stored inventory cannot be read refuses with `plan_seal_unreadable`.
3. **The authorised holdout stage.** The stage declares `evaluation.holdout` naming that
   snapshot; the campaign is pinned to the module whose current LOCKED plan pins it; that plan
   sets `sealed_holdout.claim_scope` (optional, placeholder example `holdout-claim-0`), and the
   stage's `claim_scope` equals it. A plan without `claim_scope` authorises no stage, so under it
   no stage can ever receive the snapshot.
4. **Never a fold stage.** A holdout stage for a sealed snapshot must not carry a split lock
   (`gate_evidence`). A holdout stage is final and its outputs feed no stage and no other
   campaign, so it is not upstream of a fold stage either. No fold stage is exempt from its
   fold-end bound for the pinned snapshot.
5. **Once, in any scope.** A claim on a sealed digest by any other campaign, in any claim scope
   and any project, refuses a second one. A claim that ended without a score (`spent`) still
   counts. This is checked at submit, at approval and inside the transaction that opens the
   claim; a re-approval of the claiming campaign is not refused by its own claim. Inside that
   transaction a stage that already holds its claim is handed it back only after the plan checks
   pass again. When the claim on the sealed digest is in another project, the reason names no
   campaign, scope, status or partition prefix, and neither does the runner's detail for a claim
   it finds inside the claim transaction. The bytes, not the digest, open once: the authorised
   holdout stage is also refused `holdout_already_claimed` at submit, at approval, before input
   release and inside the transaction that opens the claim when another campaign holds a claim,
   in any scope and any project, on a different partition that shares a non-empty file with the
   pinned snapshot (a claimed artifact with that sha256, or a stored snapshot whose inventory
   lists it). So re-locking a plan to pin a byte-identical copy of an already-claimed sealed
   snapshot (composed or re-registered under a new id) opens nothing. The other claim need not
   be on a sealed snapshot: an ordinary holdout claim, in any project, on a partition that
   shares only a common file (a README, say) with the pinned snapshot blocks the pinned holdout
   the same way. When that claim is in another project, the shared-file reason names no
   campaign. When two refusals apply, the earlier check's is reported. The release re-check
   first reads the plan seals (unreadable: `plan_seal_unreadable`) and refuses any input of the
   stage as in rule 2 (`plan_sealed_input_refused`, or `sealed_partition` for an ordinary
   sealed partition or a holdout stage's output); only when no input is refused does it consult
   the plan check. That check, for a holdout stage on a pinned snapshot, is authority (rule 3,
   `holdout_claim_not_planned`), then a claim on the digest in any scope, then a claim on a
   shared-file copy (both `holdout_already_claimed`); for a holdout stage naming a copy of a
   pinned snapshot it is `plan_sealed_input_refused`. The claim transaction, after handing a
   stage its own still-authorised claim back and checking that its upstream stages succeeded,
   reads the plan seals (`plan_seal_unreadable`); then, for a holdout stage on a pinned
   snapshot, authority, then a claim on the digest in any scope; for any other holdout stage,
   a copy of a pinned snapshot (`plan_sealed_input_refused`); then, for every holdout stage, a
   claim on the same partition and scope in its own project; and last, for a holdout stage on a
   pinned snapshot, a claim on a shared-file copy. When the claim transaction finds a claim on
   the digest in any scope, or on the same partition and scope in its own project, the attempt
   fails with failure class `holdout_already_claimed` and an unprefixed "claimed ..." detail;
   the shared-file copy refusal in the same transaction fails it with `sealed_partition` and a
   reason starting `holdout_already_claimed:`.
6. **Fail closed.** A hook that raises or returns anything but a list of
   `{name, snapshot_id, digest}` entries refuses submit, approval and input release, and the
   data route is treated as sealed.

**Limit today.** Under a strict Trading campaign the authorised holdout stage cannot yet be
admitted: with a split policy, `as_of` stops at the sealed window's first day and a stage with no
lock holds no input available after the first test day, so a holdout input honestly available
after the sealed window is refused. Admitting it is deferred, not designed.

Refusal codes. At submit, approval and the other admission routes that run the same check
(spec validation, approved-submission and standing-approval creation) they are a 409 whose
plain-HTTP body is `{detail, code}` (spec validation and submit also
carry `problems` and `problem_count`; see campaigns.md); a delegated approval reports them as its typed reason
`spec_references_invalid`. Before an input release the attempt fails with `sealed_partition`
and the reason starts with the code. One exception: when the claim transaction finds the
digest already claimed (in any scope) or the same partition and scope claimed in the project,
the attempt fails with failure class `holdout_already_claimed` itself and an unprefixed
"claimed ..." detail:

| Code | When |
|---|---|
| `plan_sealed_input_refused` | a sealed snapshot, its bytes or its id reach a stage that is not the authorised holdout stage |
| `holdout_claim_not_planned` | a holdout stage on a sealed snapshot that the current LOCKED plan of the campaign's module does not authorise (no or another `claim_scope`, another module, no module) |
| `scoring_terms_not_enforced`, `plan_terms_not_enforced` | the plan sets a term core does not enforce yet (see "Format-only plan terms") |
| `holdout_stage_is_fold_stage` | that holdout stage carries a split lock |
| `holdout_statistic_not_planned` | the plan declares `sealed_holdout.statistic` and that holdout stage's `metrics` are not exactly its `metric` and `report`, or one of them is `required: false` ([ADR 0343](decisions/0343-holdout-statistic-typing.md)) |
| `holdout_inputs_not_planned` | the plan declares `sealed_holdout.statistic` and that holdout stage's inputs are not exactly the holdout input, its `model_inputs` and inputs whose digest is a plan pin, or a model input holds more than one file |
| `holdout_already_claimed` | another campaign already holds a claim on the sealed digest, or on another partition sharing a non-empty file with it, in any scope |
| `plan_seal_unreadable` | a module's `plan_sealed_inputs` hook raised or returned a wrong shape, the installed module that owns a locked plan's namespace has no such hook, or a sealed snapshot's stored inventory cannot be read |

**Date seal: `sealed_holdout.connectors` (ADR 0345).** A plan may name 1 to 16 distinct
connector ids in `sealed_holdout.connectors`. Unset, it is left out of the dump, so the plan
keeps its digest and seals no window. Core reads it through the optional hook
`plan_sealed_windows(extension)` over every LOCKED version, current or superseded; from the
moment such a version locks, the data API refuses, for every principal including the owner and
permanently, any cut of a named connector whose event range can meet `sealed_holdout.start` to
`end` (inclusive UTC days): an unbounded `as_of_cut`, one whose `event_bound` reaches the
window with no `event_floor` after it, and every `log_export` (`sealed_window_refused`, at
propose, execute, export and availability, and in the fold-cut builder). An `as_of_cut` whose
`event_bound` is before the window's first day, whatever its `as_of`, or whose `event_floor`
is after its last day, still leaves. A cut made before the lock, the sealed cut included, can
no longer be exported after it, so build and export the sealed cut under a seal-waiver lock
first and re-lock with the snapshot pin and `connectors` (ADR 0342's two-lock sequence).
With `connectors` set, `start` and `end` must be calendar days with `start` on or before
`end`, and core refuses a lock whose windows it could not read (409
`experiment_content_invalid`), so one impossible day cannot block every cut after the lock.
`GET /data/sealed-windows` (`tessera data sealed-windows`, `tessera_data_sealed_windows`)
lists the windows; `installed: false` flags a connector id no available connector has (such a
window seals nothing until one does, so check it after locking). Unreadable windows refuse every cut and export of every connector
(`plan_seal_unreadable`); a module without the hook declares none, but only after the byte
seals read cleanly, so a module rolled back past `connectors` still refuses.
The security-master routes and CLI obey the same windows for every principal, the owner
included ([details](trading-security-master.md#sealed-windows)). The seal is per connector:
name the bars' connector and `trading.secmaster.vendor` / `trading.secmaster.edgar` too, or the
cuts of the ones left out stay exportable.

**Stated limits:** a plugin that opens a connector log directly has to enforce the seal itself
(the shipped ones do); admission does not check uploaded snapshots against the windows (a snapshot's
`sources` is written by the uploader); ingests are not refused; files already on
the operator's disk are out of reach; and, as for byte seals, the off switch or an uninstall
drops the windows. Do not roll the module back past `connectors` once a plan using it is
locked.

**Holdout statistic (ADR 0343).** A plan with a `claim_scope` may also declare
`sealed_holdout.statistic: {metric, report, model_inputs}`. The claim then opens with a typed
`statistic` (`metric`, `experiment_id`, `plan_digest`, `model_inputs` with digests) and closes
with its measured `value`, always a finite number on a `scored` claim; claims under a plan without it carry no `statistic` key. Whatever the
plan declares, the returns a plan-sealed holdout stage wrote take no gate or diagnostic score,
with or without `campaign_id` (`score_source_is_holdout`, 409). The check matches the periods
digest only. Once a plan with `statistic` is locked, do not roll the module back past the release
that introduced it: `plan_seals` would fail closed.

**Residual: uninstalling the module drops its seals.** Core reads a plan's pins through the
owning module's hook. A plan namespace whose module is no longer installed cannot be read and
is skipped, so its pins seal nothing until the module is installed again. Only uninstalling
drops seals: an installed module version without the hook (a downgrade) that owns a locked
plan's namespace refuses with `plan_seal_unreadable` instead.

**What the seal covers.** The seal is on the pinned bytes: the pinned snapshot's digest and id,
and the sha256 of each of its non-empty files as its stored inventory lists them. Admission does
not read the dates of a snapshot's rows, so a different snapshot cut from the same raw data,
with different file bytes, is not caught by the byte seal. The date seal below closes the data
API's own routes for the connectors a plan names; for uploaded snapshots, that no other
snapshot holds rows from the sealed window is still vouched for by the plan author, not
checked. The file seal also over-refuses:
any other snapshot that holds a non-empty file byte-identical to one in a sealed snapshot (a
common schema or README file, say) is refused in every project, permanently, under any id. A
locked plan version cannot be removed, so this cannot be undone.

**Operator recovery: a snapshot refused for a shared file.** Nothing unseals a pinned snapshot,
and re-pinning does not reopen claimed bytes: a holdout stage on a pinned snapshot that
shares a non-empty file with an already-claimed partition is refused `holdout_already_claimed`
(rule 5). Re-pinning a copy whose bytes were never claimed is not refused. Locking a new plan
version is not refused for that reason; the holdout stage on it is.
For a stage that is not the holdout stage, the fix is to the refused snapshot itself: register
it again under a new id without the shared non-data file (drop it, or alter its bytes), so it
shares no non-empty file with any sealed snapshot. A new window to evaluate on needs a new
snapshot that shares no non-empty file with any sealed or claimed snapshot; pin its id and
digest in a new plan version and lock it.

## Gate series

A gate score's returns are a list of periods. Its canonical bytes (`periods_bytes`, sha256
`periods_digest`) must be an output of the producing attempt; `tessera_trading.scoring.
write_periods_output` writes them. A row has one of two forms:

* **Three keys** `{period, gross_return, turnover}`: the absolute series. These bytes are the
  same as before this change, byte for byte.
* **Five keys** `{period, gross_return, reference_return, reference_scale, turnover}`: the book's
  own gross return, a reference return and a per-period scale. Every row carries both
  reference keys or none; mixed rows are refused.

The locked plan chooses the gate series with `scoring.series = {"kind": "reference_adjusted"}`;
absent means `absolute`. For a reference-adjusted plan the scorer, not the stage, computes

`net_t = gross_return_t - reference_scale_t * reference_return_t - turnover_t * bps_per_turn / 10000`

with `bps_per_turn` from the plan. The reference leg is never costed. Turnover is the stage's
own number, by convention the half-sum `0.5 * sum|w_t - w_(t-1)|` the plan's text defines; the
scorer does not compute or check it. Gate refusals:

| Code | When |
|---|---|
| `score_series_incomplete` | a reference-adjusted plan and a period without both reference fields, a non-finite reference value, or a reference leg that is zero on every period |
| `score_series_unplanned` | an absolute plan and periods that carry a reference field, so a reference leg is never silently ignored |

A gate request cannot name the series; only a diagnostic may (see "Diagnostics"). The stored
result of a non-absolute score adds `series` and the book, reference and scale arrays.

What it does **not** prove: that the three numbers per period are what the plan says. They are
computed privately from data the control plane never sees; the binding proves only that the
stage's output holds them and that the subtraction is framework code.

### One-way and round-trip costs

`bps_per_turn` is charged on one unit of the turnover the stage reports, so the number to lock
depends on two conventions. `tessera_trading.turnover` names them:

| Turnover convention | Formula | Selling all of A to buy B |
|---|---|---|
| `half_sum` (one-way; the framework's convention) | `0.5 * sum\|w_t - w_(t-1)\|` | 1.0 |
| `sum_abs` (traded notional, two-way) | `sum\|w_t - w_(t-1)\|` | 2.0 |

A cost is quoted `per_side` (basis points of each buy and of each sell) or `round_trip` (a buy
and its matching sell together, twice the per-side number). The `bps_per_turn` to lock is:

| Quoted cost | `half_sum` | `sum_abs` |
|---|---|---|
| 10 bps `per_side` | **20** | 10 |
| 20 bps `round_trip` | 20 | 10 |

Worked example. A book moves from 100% A to 100% B at 10 bps per side. It sells 1.0 and buys 1.0
of notional, so it pays 10 + 10 = 20 bps. Half-sum turnover is 1.0, and `1.0 * 20 / 10000` is
0.0020, as it should be. Locking `bps_per_turn: 10` would charge 0.0010, half the cost, and
nothing in the score would show it. Check the combination before proposing the plan:

```python
from tessera_trading.turnover import check_cost_declaration, turnover_between

turnover_between({"A": 1.0}, {"B": 1.0}, "half_sum")  # 1.0
check_cost_declaration(convention="half_sum", basis="per_side", quoted_bps=10, bps_per_turn=10)
# TurnoverCostMismatch: turnover_cost_mismatch: 10 bps per_side with half_sum turnover requires
# bps_per_turn 20, not 10; it would charge 0.5x the quoted cost
```

The module also has `convert_turnover`, `convert_cost`, `required_bps_per_turn` and
`turnover_cost`. It is an authoring aid only: scoring, plan validation, the plan schema and plan
digests do not use it. `portfolio.turnover_definition` stays free text and is not parsed, so the
author states the convention in the call and should state the same one in the plan's text.

### Sensitivity to cost

One cost assumption can hide a result that disappears at a slightly higher one. Each view of
`tessera-trading-evaluation` therefore carries `cost_sensitivity`, beside its usual numbers, which
stay net of 10 bps. All costs in it are **one-way**: basis points of each unit bought or sold
(`per_side` on `sum_abs` turnover in the tables above). Halve a round-trip quote before you use it.

| Field | Meaning |
|---|---|
| `points` | At 5, 10 and 20 bps: mean and cumulative net active return, `information_ratio`, and `positive_edge` (the mean is above 0) |
| `break_even` | The cost at which the mean net active return is 0. `bps` is null with status `no_turnover` (nothing traded) or `negative_gross` (a loss before costs) |
| `positive_edge_at_every_cost` | Whether the mean stays above 0 on the whole grid |
| `liquidity_scaled` | The same grid with each trade's cost scaled by the liquidity of its name |

- **Annualized numbers** are null unless you give `periods_per_year`: the rows do not say how often
  the book rebalances.
- **The views are dollar neutral**, so their return is already active and the information ratio is a
  Sharpe ratio without a risk-free rate. For a long-only series, call `cost_sensitivity` with
  `benchmark_returns`.
- **The trades are fixed.** A strategy that weighs trades against cost would trade less at 20 bps.

**Liquidity scaling.** A trade pays `bps * (reference / dollar_volume) ** 0.5`, at least the flat cost
and at most ten times it. The reference is the median dollar volume of the view's names on that day.
`tiers` splits the trades at the reference and at a tenth of it, and gives each tier's share of
trading, effective cost and drag on the return. This is a proxy for the spread, not an estimate: no
quote is read and the exponent is an assumption. Use it to see whether a result depends on thin names.

The `views` input of `tessera trading evaluation` takes the settings as `costs`:

```json
{
  "bps_grid": [5, 10, 20],
  "periods_per_year": 252,
  "liquidity": {"reference_dollar_volume": 50000000, "exponent": 0.5, "max_multiplier": 10}
}
```

In Python, `cost_sensitivity`, `break_even_bps` and `liquidity_scaled_sensitivity` take any return
series. `tessera trading diagnostics timing --cost-grid-bps 5 10 20` adds the flat grid and the
break-even cost of each synthetic book. None of these numbers is a gate verdict.

## Statistic criteria

A plan may declare statistic criteria under `scoring.criteria` (at most 8). Placeholder example:

```json
"criteria": [
  {"name": "example_statistic", "statistic": "mean", "level": 0.9,
   "block_size": null, "kill_when": "interval_low_le", "threshold": 0.0}
]
```

`statistic` is `mean` only; `level` lies in (0.5, 1); `block_size` null uses the harness default
block length; `kill_when` is `interval_low_le` or `estimate_le`. The moving-block bootstrap uses
the plan's `scoring.n_resamples` and `scoring.seed`. A request cannot set any of these; a
malformed criterion makes the plan's scoring terms invalid (`scoring_terms_missing`).

A gate request sends `evidence_series: {name: [{period, value}, ...]}`. Each series is bound
like the returns: the sha256 of `series_bytes(name, rows)` (canonical
`{"name": ..., "rows": [{"period", "value"}]}`; `write_series_output` writes it) must be an output
of the same attempt that produced the returns. The name is inside the bytes, so one file cannot
serve two criteria. Refusals, each fail closed:

| Code | When |
|---|---|
| `score_evidence_missing` | a plan criterion has no series |
| `score_evidence_unplanned` | a series the plan does not declare, any series under a plan with no criteria, or a series on a diagnostic score |
| `score_evidence_unbound` | the series digest is not an output of the attempt that produced the returns |
| `score_evidence_misaligned` | the series' periods are not exactly the returns' periods, in order |
| `score_input_invalid` | a value is not a finite number |

**Either fires.** A criterion fires when its bootstrap interval's low bound (`interval_low_le`)
or its estimate (`estimate_le`) is at or below its threshold; a non-finite estimate or bound
fires. The result is `killed` when the net-Sharpe kill rule fires **or** any criterion fires,
and `detects_edge` is false when killed. When only a criterion fires, `kill.fired` stays
false while `killed` is true; `killed` carries the verdict, and consumers read `killed`. The stored result gains `criteria` and `killed`, and
the binding gains `evidence: {name: digest}`, only when the plan declares criteria.

What it does **not** prove: that each value is an honest statistic over the right names. The
framework sees one number per period and computes the mean and interval itself.

## Stage declarations

A plan may ask every gate stage to write a declaration file under `scoring.declarations` (at
most 8). Placeholder example:

```json
"declarations": [
  {"name": "example_exclusion", "kind": "row_exclusion",
   "rule_id": "example-rule", "basis": "delisting_policy"}
]
```

`basis` is optional and names a key of the module's pinned gate inputs. Each gate stage writes
one file per plan declaration (`write_declaration_output`; canonical bytes
`declaration_bytes`):

```json
{"version": "tessera-stage-declaration-v1", "kind": "row_exclusion",
 "name": "example_exclusion", "rule_id": "example-rule", "stage_key": "fold0",
 "candidate_rows": 1000, "excluded_rows": 10,
 "excluded_digest": "<sha256 of the excluded row keys>",
 "basis_digest": "<sha256 of the pinned input the rule read>"}
```

Exactly these keys; `basis_digest` may be omitted; counts are non-negative integers. The gate
request sends the files' contents as `declarations`. For every plan declaration and **every
gate stage** of the stored spec, not only the producing one:

| Code | When |
|---|---|
| `score_declaration_missing` | no submitted declaration with that name and stage key |
| `score_declaration_unbound` | its digest is not an output of that stage's final succeeded attempt (`stage_key` is inside the bytes, so one stage's file cannot stand for another) |
| `score_declaration_rule_mismatch` | its `kind` or `rule_id` differs from the plan's |
| `score_declaration_basis_mismatch` | the plan names a `basis` and `basis_digest` is not the module's pinned digest of that name |
| `score_input_invalid` | a malformed file, `excluded_rows > candidate_rows`, a duplicate, a declaration the plan does not ask for, one for a stage that is not a gate stage, any declaration under a plan with none, or declarations on a diagnostic score |

Zero excluded rows is accepted and visible. The stored binding gains
`declarations: [{name, stage_key, digest, rule_id, candidate_rows, excluded_rows}]`, so an auditor
reads the counts from the score.

What it does **not** prove: that the rows were in fact left out. Like the delisting pin, it
proves presence, binding and consistency with the plan, not behaviour.

## Diagnostics

A `diagnostic` score is never gate evidence. It stores `binding: null`, and the store refuses a
diagnostic result with a binding (`score_input_invalid`). Recording one does not change any gate
score.

* **Label.** A diagnostic may carry a `label` (never `"gate"`) and choose its `series`:
  `absolute`, `reference_adjusted` or `reference_unit_scale` (scale 1), so the raw and unit-scale
  series are recomputed from the same bound periods. A gate score carries no label and no series
  (`score_input_invalid`).
* **Planned.** A plan may declare `scoring.diagnostics` (at most 32), placeholder example
  `[{"label": "zero_cost", "bps_per_turn": 0.0}]`, with an optional `series`. A diagnostic of a
  campaign whose label the locked plan declares takes its cost and series from that entry and
  every other term from the plan; a different requested value is `score_terms_differ_from_plan`.
  A planned diagnostic is also refused (`score_plan_mismatch`) when the campaign's receipt does
  not bind the module's current plan, the same binding the gate path requires, so a re-lock
  cannot score an old campaign's output under the new plan's terms.
  Any other label is ad hoc. The stored result records `diagnostic: {label, planned,
  source_bound}`, where `source_bound` says whether the periods are an output of a final
  succeeded attempt of any stage of the campaign's succeeded receipt. It is information, not a
  gate.
* **Prerequisites (ADR 0344).** A plan may declare `scoring.prerequisites` (at most 8),
  placeholder example `[{"label": "zero_cost", "stage": "gate", "output": "out/returns.json",
  "detects_edge": false}]`. Each `label` must be one of the plan's `scoring.diagnostics` (each
  at most once); `stage` and `output` name where its returns must come from; `detects_edge`
  (optional) is the only pass condition. When the plan declares prerequisites, every labelled
  diagnostic of a campaign of that module also records `source_stage` and `source_output` under
  `diagnostic` (the prerequisite's own stage and path when the returns are bound there, else
  the first place they are bound, else null). A gate compute or record then needs, for each
  prerequisite, a stored diagnostic of the same campaign and receipt with that label,
  `planned: true`, `source_bound: true` and that stage and output: none is
  `score_prerequisite_missing`, and a latest one whose `detects_edge` differs from the
  condition is `score_prerequisite_failed` (both HTTP 409). The gate binding gains
  `prerequisites: [{label, score_id, result_digest, stage_key, output}]`. A plan without the
  key keeps its digest, terms, bindings and input digests. A module older than ADR 0344
  refuses a plan that carries it: do not roll the module back past that release while such a
  plan is locked.
* **A fold's output.** A gate score takes its returns from the scored stage only; a single fold
  stage's output may still be scored as a diagnostic (it is then `source_bound`, never bound).
* **Counting is the owner's.** A diagnostic score adds no ledger entry and `n_trials` does not
  count it. Every series a human looked at is recorded by the owner with `record_attempt`.

## Market state and regime overlap

The optional `tessera-trading-marketstate` package is a library with two parts. It adds no command,
route or tool, places no orders, and its numbers are diagnostics, never a gate verdict.

- **Market state.** A short list of numbers that describe the whole market on one session: how
  much it moves over 20 and 60 sessions, how far stocks spread apart, how closely they move
  together, its 60-session return and momentum, Treasury yields and their slope, and, when the
  data is there, VIX and a credit spread.
- **Overlap.** Whether recent sessions look like the history before them. `auc` says how well a
  simple classifier tells the two apart (0.5: they look alike; 1: nothing in common).
  `ess_share` says how much of the history still counts once it is weighted to look like the
  recent window. `k_hat` warns when a few sessions carry most of that weight. The arithmetic is
  that of `tessera-trading-shiftbench`, reused as it is, with the same thresholds.

**Point in time.** A state uses only values already published at its decision time. If a value was
revised later, the state keeps the number that was known then.

**Missing data is reported, not filled.** A series that is absent or older than its configured age
gives an empty value with the reason; it is never set to zero or carried forward past that age. The
comparison leaves out sessions with a missing value and lists them, and the report names the last
session it used. It expects a state for every session: it cannot notice one that was never built.

**Only like is compared with like.** The comparison refuses states that were built with different
settings or from different kinds of returns, raw states mixed with normalised ones, and states with
different data labels, such as synthetic and real data.

Definitions, reasons and an example are in the
[package README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-marketstate/README.md).

## Real versus resampled replay

A backtest can win only because the policy fits the exact history it was run on.
`run_resampled_replay` in `packages/tessera-trading-strategy` looks for that. It replays the book on
the real price tape, then on many rearranged copies of it, and compares the results. It is a Python
function with no command. Its default resampler needs the optional `tessera-trading-stress` package;
with your own `resample_blocks` that package is not needed.

**How a copy is made.** Runs of consecutive sessions (15 by default) are drawn at random, with
replacement, and laid end to end on the real calendar. All names move together, and each session's
market inputs move with its returns. The policy's forecasts are **built again for every copy**; the
real tape's forecasts are never reused.

**Names that are listed or delisted during the history.** A block can start on a session where a held
name is not listed. The copy's book is then paid in cash at the name's last price. When a copy draws
the session that pays a final price, its book is paid that price, as on the real tape.

| Input | Meaning |
|---|---|
| `tape` | the adjusted opens and decision times; `replay_tape_from_panel` makes it from a panel |
| `forecaster` | your function: it gets a tape and returns that tape's `SessionForecast`s |
| `markets` | the book's market inputs, for **every** session of the tape |
| `book` | a `ReplayBook`: planner settings, limits and optional guard, as in the backtest. With your own planner, set `planner_label` to its name, version and settings |
| `final_prices` | what holders of delisted names were paid, as in the backtest; above 0 |
| `seed`, `n_resamples`, `block_sessions` | the draws: 100 copies by default |
| `thresholds` | an `OverfitThresholds`, see below |
| `resample_blocks` | optional: your own function to draw a copy, called with a return tape, `seed` and `block_sessions`. It returns an object with `tape`, `seed` and `block_starts`; the function's docstring says how to make the tape |

**What comes out.** The metrics of the real replay and of each copy, with the copy's seed and block
starts. For each metric compared: the real result minus the median copy (`gap`), its `percentile`
among the copies, a `p_value`, the median copy as a share of the real result (`retention`), and
quantiles. Equal inputs and seeds give the same JSON, byte for byte.

**The flag** is read from one metric, the cumulative net return unless you choose `return_ratio`:

| Flag | When |
|---|---|
| `overfit` | both signs below |
| `fragile` | either sign: the real result is in the upper tail (`p_value` at most 0.05), or the median copy keeps less than half (0.5) of a real result above 0 |
| `none` | neither |

The p-value is (1 + copies at least as good) / (1 + copies), so 0.05 needs at least 19 copies; fewer
are refused. The two limits are conventions, not calibrated values.

**Refusals** are a `StrategyError` with one of these codes:

| Code | When |
|---|---|
| `invalid_resampled_replay` | a tape, setting, threshold, final price or planner label is not valid; the history or the number of copies is too small; or a session has no market inputs |
| `resample_refused` | the resampler refuses the tape or the block length (the default one takes 10 to 65 sessions), your own resampler returns something other than resampled returns of the same names and sessions, or the history reaches the sealed holdout |
| `replay_forecast_invalid` | the forecaster returned nothing, or something other than `SessionForecast`s |
| `replay_book_refused` | the book refuses the forecasts or inputs of a tape; the detail names the tape and gives the book's reason |
| `replay_not_comparable` | a copy covers another number of periods than the real tape, or the deciding metric is undefined on some tape |

Other codes keep their usual meaning in the package: `non_session_row`, `optional_package_absent`,
and for a forecast that cannot be traded `forecast_not_before_fill` or `invalid_book_inputs`.

**Limits**

- The output is labelled `resampled` and is **not a gate verdict**. No flag does not mean that the
  policy is good.
- It does not find a forecaster that reads ahead on the tape it is given: that wins on every copy.
- It does not find a policy that memorized which *names* did well over the whole history. Names keep
  their own returns in every copy. It finds memorized *dates*.
- A real signal that needs more sessions than a block is cut where blocks join, and can be flagged.
  Use blocks longer than the signal's look-back; 10 to 65 sessions are allowed.
- About one honest policy in twenty is in the upper tail by chance, and in a noisy history the median
  copy can keep less than half. Read `fragile` as a reason to look closer.
- A name that leaves a copy can be listed again in a later block, which a delisted name is not on the
  real tape. Its prices go on from its last open, without the payout.
- Money from a name that left waits in cash for the next forecast, as after a payout on the real tape.
  Copies can have more such exits than the real tape, so with rare forecasts they hold more cash.
- A gap in a name's opens while it is listed is a halt: the holding stays in the book without a
  price, on every tape. The same happens after the last open of a name without a final price, but in
  a copy only until a block starts where the name is not listed. Supply final prices for delisted
  names, or the real book and the copies differ here.
- `settings_digest` cannot cover the code of your own planner or forecaster. Without a
  `planner_label`, two different planners give the same digest.
- The forecaster sees adjusted opens only, not the panel's other fields.
- The history must hold at least four blocks, and end before the sealed holdout.

## Market model skeleton

The optional `tessera-trading-marketmodel` package and the `workloads/trading-marketmodel` recipe hold
the skeleton of a transformer that scores stocks one and five sessions ahead. It has about one million
parameters. It runs on synthetic panels only, has no trained weights, and claims no skill. The package
is a library without PyTorch and adds no command, route or tool; only the workload needs PyTorch.

- **Shape.** Each layer reads a stock's own past sessions, then the other stocks of the same session.
  Later sessions are never visible. Each horizon is one direct output; a rollout is refused.
- **Inputs.** The panel's ratio and rank tokens, never a price level, with one- and five-session labels.
  A token or label not yet known at the cut is refused, and a missing token is not filled in.
- **Parity.** The model passes the training/serving parity check with zero flips on synthetic panels, on
  the CPU in float64. The tests that show it need PyTorch and are skipped without it.
- **Real data is refused.** It would first need a passing parity record with zero flips for each output.
  Even then the gate refuses with `real_training_closed`: real training stays closed until baseline
  qualification passes.

See the [package README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-marketmodel/README.md) and the
[workload README](https://github.com/blankenshipz/tessera/blob/main/workloads/trading-marketmodel/README.md).

## Walk-forward input bounds

Admission (`check_spec_availability`, at submit, approval and every other admission path) caps
each input's declared availability per stage. The bounds apply whenever the spec carries
`as_of`, which is always under a strict module (a strict module refuses a spec without it,
`as_of_required`).

A stage with a single `split_lock_id` may declare `gate_evidence.test_inputs: [<input name>, ...]`:
"this input holds this fold's test-window rows; it is for evaluation". The declaration is part of
the approved spec, so it is in the spec digest, and it is omitted when absent.

Each input has a *cap*; its `available_at` (snapshot declaration or dated rows; an `artifact`
input's source `as_of`) must not be after the cap, and never after `as_of`.

| Stage | Input | Cap | Code when later |
|---|---|---|---|
| Fold stage (one lock) | not in `test_inputs` | the fold's training end (as today) | `as_of_after_fold_train_end` (existing) |
| Fold stage (one lock) | in `test_inputs` | the fold's **test end**: next midnight UTC after the lock's last `test` key (day keys), or the last `test` key (timestamp keys) | `as_of_after_fold_test_end` (new) |
| Any stage feeding a fold stage through stage inputs | every input | the earliest training end of the folds it feeds (as today, `_fold_bounds`) | `as_of_after_fold_train_end` |
| Aggregating stage (`split_lock_ids`, 12.3), and a stage with no lock that feeds it | every non-stage input | the **first test day**: the earlier of the plan's first test day (strict, when known) and the earliest `test` key of its locks. The aggregator reads fold outputs through stage inputs; it holds no raw test-period rows. A fold stage feeding it keeps its own training end | `as_of_after_fold_test_end` |
| Any other stage, strict campaign whose module declares a split policy | every input | the plan's first test day (the instant `as_of` is bounded by today) | `input_after_plan_test_start` (new) |

In this table, "as today" and "new" are relative to the change that introduced the per-stage
bounds; "12.3" is the lock-set form of `gate_evidence` (`split_lock_ids`).

Structural rules:

1. `test_inputs` only on a single-lock stage, only names of that stage's `snapshot` inputs,
   unique. Refused at parse (a 422 like every other spec shape error).
2. A stage that declares `test_inputs` must not feed, through any chain of stage inputs, another
   stage that carries a single split lock: `test_input_feeds_fold` (409). Its outputs may feed
   the aggregating stage and stages with no lock. Without this, fold N's test rows could reach
   fold N+1's training through an output (their dates overlap by the embargo).
3. **`as_of` ceiling.** In a strict campaign whose module declares a split policy, `as_of` must
   not be after the start of the sealed window: `as_of_after_sealed_window_start`. This replaces
   `as_of_after_plan_test_start` for those campaigns only; a strict module with no split policy
   keeps that rule and code. Since every input must be available by `as_of`, nothing declared
   available inside the sealed window is admitted to any stage.
4. Non-strict campaigns: the first four rows apply whenever the spec carries `as_of`; row five
   and rule 3 are strict-only.
5. The sealed snapshot itself is governed by the plan seal (see "Sealed holdout snapshot"), by
   digest and id, not by dates. There is no date exemption for it.

**What the framework enforces, and what is only declared.**

| Claim | Status |
|---|---|
| An input not declared as a test input, on a fold stage or anything upstream of it, has a declared availability no later than the fold's training end | **Enforced** at submit, approval and every other admission path that calls `check_spec_availability` |
| A test input's declared availability is no later than the end of *that fold's* locked `test` partition; the end is read from the stored lock rows, not from the spec (this read does not verify the lock's digest; the `purged_walk_forward` check does) | **Enforced** |
| The test-input class cannot be used on a stage without a single fold lock, on a stage output, or on a prior campaign's output | **Enforced** (parse) |
| A fold's test input cannot reach another fold's stage through outputs | **Enforced** (`test_input_feeds_fold`) |
| In a strict campaign whose module declares a split policy, no input declared available after the first instant of the sealed window is admitted (an input available at that first instant is) | **Enforced** (`as_of` ceiling) |
| The pinned sealed snapshot's bytes reach no fold stage | **Enforced** by section 1, by digest |
| `available_at` is true | **Declared** by whoever built the snapshot (`dataset-manifest.json`), except dated-rows snapshots (ADR 0199), where it is derived from the rows |
| The snapshot's rows lie inside the window its date implies (a "training cut" holds no test rows; a "test cut" holds nothing later than the test end; neither holds sealed-window rows) | **Declared.** Admission does not read rows. Row-date `coverage` (Q1, section 1.2) is the companion that would turn this into a check; still open |
| The stage's code uses a test input only to evaluate and never to fit | **Not enforceable.** A stage is one container; it sees all of its inputs (`/inputs/<name>/...`). The record shows which input was declared for which side (the approved spec) and that it was delivered (the receipt lists it as an input of the attempt); it cannot show what the code did with it |

In this table, "section 1" is the plan seal described under "Sealed holdout snapshot", and
"Q1, section 1.2" is the open question of a row-date `coverage` check.

**Test-input tail.** A plan may declare `test_input_tail` (`days`, `horizon_sessions`) so that an
event-bounded dated-rows cut may be available after the fold's test end, by at most the declared
days. [Trading fold inputs](trading-fold-inputs.md) explains the cut and the admission rule; the
contract is in
[the event-bounded cuts decision](decisions/0348-event-bounded-cuts-and-test-input-tail.md). A plan
without `test_input_tail` is admitted exactly as described above.

A stronger arrangement costs nothing new: two stages on the same fold lock, a training stage with
no `test_inputs` whose output (the fitted model) feeds an evaluating stage that declares them.
Then "the training stage never received test-window bytes" is enforced. It still does not prove
the evaluating stage did not refit. The framework permits both shapes and requires neither.

For a pipeline author: one snapshot holding every year cannot be an honest input to any fold.
Each fold needs a training cut (available by its training end, a few sessions before the test
year because of the embargo) and a test cut (available by its test end).

## Scored stage

Two rules, both at gate-score time, both fail closed.

1. **Named by the plan.** `scoring.gate_stage: "<stage key>"` (optional, omitted when absent).
   When the locked plan sets it, the returns must be an output of that stage's final succeeded
   attempt; any other stage is `score_stage_not_planned`. A gate binding's `stage_keys` keeps its
   meaning (the stages that are gate evidence).
2. **Covers every fold.** When the campaign's module declares a split policy, the scored stage's
   locks must test exactly the plan's declared test years: a single fold's stage in a multi-year
   plan is `score_stage_partial`. A split policy that cannot be read, or a lock that cannot be
   verified, is the same refusal. This holds even for a plan that sets no `gate_stage`; admission
   allows at most one stage to carry the full lock set, so for a walk-forward plan with two or
   more test years there is exactly one scoreable stage either way. A plan with one test year
   has no lock set; it is scored from a single-lock stage, and two such stages may share that
   lock, so without `scoring.gate_stage` either may be scored.

The stored binding gains `stage_key` when the plan names the scored stage, and
`split_locks: [{lock_id, membership_digest}]` (in listed order) when the scored stage declares a
lock set (`split_lock_ids`), so the score itself names every lock it rests on.

**Named output.** `scoring.gate_output: "<output path>"` (optional, omitted when absent; a relative
POSIX path with no empty, `.` or `..` segment and no leading or trailing whitespace). It requires
`scoring.gate_stage`: without a named stage the path would bind on whichever gate stage matched
first, so plan validation refuses `gate_output` alone (`plan_gate_output_without_stage`, carried
in the validation message: the dry-run validate route answers 200 `valid: false` with the code in
the field error on `extensions.trading.scoring`, and the create route answers 400 `invalid` with
it in `detail`; neither has a per-error code field), and a stored plan that carries it alone fails closed with
`scoring_terms_missing` when a score is proposed. When the locked plan sets it, the returns must
be the scored attempt's output recorded at that path (the stage's declared output `path`),
compared as an exact string. A declared output path may in principle carry edge whitespace, but a
plan path that does would refuse every score or bind a path that only looks like another, so the
plan refuses it. Another output of the same stage, or a scored stage with no output at that path,
is `score_output_unbound`. The output path adds nothing to the binding. A plan without
`gate_output` accepts any output of the scored stage, as before.

**Score ordinal.** A stored gate score carries `plan_ordinal`, its position among gate scores
recorded under the same plan digest in any program (1 for the first), and `plan_not_first`,
true when an earlier gate score under that plan exists. It is counted from the stored rows in
the same write transaction as the insert and kept beside the result, outside `result_digest`,
so a rerun of unchanged inputs names the same digest and is still visible as a rerun. A
diagnostic score has `plan_ordinal: null` and does not count. A score stored before the
ordinal existed derives it from the append-only rows recorded before it.

**Gate-compute record (ADR 0344).** `POST .../scores/compute` stays a read-class route, but
every gate compute that passes auth and resolves its plan appends one row to
`research_attempt_score_computes` (schema 102): computed, with its result digest and
`plan_compute_ordinal` (its position among computed gate results under that plan digest in any
program), or refused, with the code only. The compute answers `compute_id` and
`plan_compute_ordinal`; a stored gate score answers `plan_computes_before`, the computed gate
computes under its plan recorded before it. None of these is in `result_digest`. A diagnostic
compute writes nothing and answers null for each. A gate compute during a restore hold is
refused, since it cannot be recorded. `GET /attempt-programs/{id}/score-computes`
(`tessera ledger score-computes`, MCP `tessera_attempt_score_computes_list`) lists a program's
rows. Computes before schema 102 were never recorded.

**Who sees the plan.** Scores, recorded computes and holdout claims name the locked plan to the instance owner
only. Anyone else gets null there, with `plan_ref_withheld: true`. See
[private plan references](trading-read-surfaces.md#private-plan-references).

A module with no split policy and a plan with no `gate_stage` behaves as before: the returns may
come from any gate stage. A diagnostic score is unaffected (see "Diagnostics"). The evidence
series is bound to the same attempt as the returns, so it follows the scored stage.

**Checked at admission.** When the campaign's module requires `purged_walk_forward` (a strict
module with a split policy) and the locked plan sets `scoring.gate_stage`, submit and approval
also refuse a campaign whose spec has no gate stage with that key, or whose named stage does not
measure exactly the plan's fold locks (the full lock set; the single fold lock for a one-year
plan). The refusal is `score_stage_not_planned` (HTTP 409), the code a gate score would get
later, so such a campaign is refused before it runs. This binds every strict campaign under
such a plan, including one meant only for diagnostics: a campaign of per-fold stages alone,
which was admitted before and could take diagnostic scores, must now also carry the scored
stage. A plan without `gate_stage`, or whose
scoring terms cannot be read, is admitted as before; the gate score still applies both rules
above. Test: `tests/test_planned_stage_admission.py`.

## Format-only plan terms

The plan format accepts these fields before core enforces them. Until it does, core refuses a
locked plan that sets one (a null counts as unset) rather than act as if the rule had run:

| Fields | Code |
|---|---|
| `scoring.cost`, `stress`, `capacity`, `min_dsr_probability`, `effective_trials`, `concentration` | `scoring_terms_not_enforced` |
| `sealed_holdout.gate_card`, `data_contract`, `error_budget_allocation`, `objective_set` | `plan_terms_not_enforced` |

The refusal (409) covers gate scores and labelled diagnostics, campaign admission (submit,
approval, standing starts, the availability dry run), the sealed-holdout claim and the fold-cut
builder. A `planned_test` or `diebold_mariano` criterion must name a slice of
`error_budget_allocation`, so a locked plan that sets one is refused with
`plan_terms_not_enforced` too, although core has the code that reads and tests it. A
`trial_count` declaration is not format only: core reads it, and the configurations it reports
raise the counted number of trials.
Tests: `tests/test_plan_terms_fail_closed.py`, `tests/test_declared_trials.py`.

## Unscored plan

A study that only writes a summary (no returns, no evidence series, no gate stage) is locked
as a plan that sets `scoring.unscored: true`. Its run is still a counted ledger entry; it can
never take a score.

**The field.** `scoring.unscored` is present only as JSON `true`; `false`, `1` and `"true"` do
not validate. An explicit `null` is the unset default and is omitted from the dump, so one plan
has one encoding. Absent means an ordinary plan,
and the key is omitted from the dump when unset, so existing plan digests do not move. It
excludes every scoring key that describes a score: `gate_stage`, `gate_output`, `series`,
`criteria`, `declarations`, `diagnostics` and `prerequisites`
(`scoring.unscored excludes scoring.<name>`). It
also excludes `sealed_holdout.claim_scope` (an unscored plan authorises no sealed-holdout
claim); `sealed_holdout.snapshot` or `seal_waiver` are still required to lock, as for any plan.
The six base terms (`bps_per_turn`, `kill_threshold`, `evidence_class`, `periods_per_year`,
`n_resamples`, `seed`) stay required by the format and are inert: nothing reads them under
`unscored`. The marker is plan content, so it is part of the plan digest: a digest is unscored
for ever or never, and removing the marker makes a new version with a new digest.

**Admission.** When the pinned module's current locked plan marks `scoring.unscored`, both
`purged_walk_forward` and `beat_baseline_and_null` (each on its own, so neither depends on the
order) refuse a strict campaign with `score_plan_unscored` (HTTP 409) when:

* any stage is a gate stage (`gate_evidence`, or named by a `role: gate` binding), or the spec
  has any `role: gate` binding;
* any stage declares `evaluation.holdout` (the one-time sealed-holdout claim);
* the spec does not bind the module's plan with `role: plan` (same id and digest).

Still checked: the module declares a readable split policy (`split_policy_unavailable`), the
module pin and config digest, strict availability (every input capped at the plan's first test
day), locked and current experiment bindings, `kill_rule`, lock-requires-seal, licensed-data and
placement checks. Skipped, because each quantifies over the fold locks of gate stages and such a
campaign has none: `split_evidence_missing`, the per-lock and plan reconciliation checks, the
lock-set rules and the scored-stage admission above. A plan whose scoring terms cannot be read
is treated as not unscored, so the ordinary rules (which demand a gate stage) apply. Submit and
approval run the same checks. These admission rules ride on the module's required checks
`purged_walk_forward` and `beat_baseline_and_null` (Trading requires both); a module requiring
neither gets none of them. The score refusal below and the sealed-holdout claim check do not
depend on them: at claim time (submit and release) a plan-sealed holdout stage is refused as
`holdout_claim_not_planned` while the module's current plan is unscored. The admitted run is receipted and counted (`n_trials`) with no
score.

**No score.** Every score request that names a campaign whose receipt binds an unscored plan
version (any status, superseded included), or whose module's current plan is unscored, is
refused with `score_plan_unscored`: gate and diagnostic, labelled or not, the compute
(read-class, recorded for a gate) and the recorded propose alike, so no statistic is returned. A diagnostic that names no campaign
is refused while the program's module's current plan is unscored.

**Supersession.** A later plan version without the marker is a new pre-registration with a new
digest. The old run still never scores (its receipt names the unscored digest). A new run under
the new digest may be scored; `n_trials` already includes the unscored run, and `plan_ordinal`
counts under the new digest. A scored plan superseded by an unscored one stops all scoring while
it is current; rows already recorded stay (append-only).

**Limits.** Stage `metrics` and the summary file are receipt content, not ledger scores, and are
never gate evidence. After the unscored plan is superseded, a diagnostic that names no campaign
is caller-typed numbers bound to no run (`source_bound: false`); the same holds at any time in a
program with no module, which nothing ties to any plan. Strict availability still caps
every input at the plan's first test day; this change does not loosen it. Tests:
`tests/test_unscored_plan_admission.py`, `tests/test_unscored_plan_contract.py`,
`tests/test_trading_admission_e2e.py`.

## Licensed data

Trading data is **licensed** (labels `historicaldata-net-license`, `secmaster-experimental`).
Three rules hold at every layer, and `tests/test_trading_licensed_guard.py` pins them:

1. It is never placed as `public`: placement classes come from the connector's declared
   label, and an unknown or unconfigured connector is refused.
2. It is computed on rented compute, Salad included, only where an owner-approved licence policy for
   each label names that custody tier. Otherwise it is refused at submit, approve, reserve, dispatch,
   data tickets and workload routes, before any lease. An unregistered provider is always refused.
3. A licensed placement needs an owner-approved licence policy.

## Security master: experimental

The security master is **not fit for research use yet**: vendor ticker mixing, a single
pattern for merger terms and company-level identity are open. It stays behind the module
gate, and its README, docs, CLI help and API tags say it is experimental. Do not rely on its
universe or final returns for any result. See the
[security master guide](trading-security-master.md).

Enforced, not only said: every security-master API response, MCP result and CLI output
carries `"experimental": true` and a note, and its data carries the licence label
`secmaster-experimental`. Core refuses any label ending `-experimental` in a gate stage
(`experimental_input_refused`, at submit, approve and reserve, through lineage; a lineage that
cannot be read is refused too). Diagnostic stages may still use it. The identity, merger-terms
and ticker-mixing defects themselves are not fixed here; they wait on the owner.

## Book controls: overlap, sector and volume

`packages/tessera-trading-book` has two controls that a caller can add to its own book step. The
planner, the replay and the command line do not run them.

* **Graded overlap control.** The caller supplies a share from 0 to 1 that says how much today's
  market resembles the past. Below a normal level the no-trade band widens and target gross falls,
  gradually, up to a full adjustment at a floor and below. The wider band holds back buys, never
  sales. Names that cannot trade keep their weight, the others make room for them, and gross that
  cannot be cut is reported. A missing or invalid share gets the full
  adjustment, unless the caller marked it as not required; the result then says it was unavailable.
  The control never starts a hold or a wind-down.
* **Sector and volume trims.** After the risk guard, positions are cut to a cap for each sector and to
  a share of each name's average daily dollar volume. The step only cuts, and the cut goes to cash.
  While a cap is set, a name whose sector or volume is not known may not grow: a new one is not
  opened, and a held one is reported as unresolved. A name with no price is not trimmed and may not
  grow. A breach it leaves is reported.

The separate check of held names against target names is now called `check_name_overlap`; the earlier
name `check_low_overlap` still works. The
[package README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-book/README.md) has the details. Tests:
`tests/test_trading_book_overlap_guard.py`.

## Universe: security types and weights

A universe is the names with the highest trailing dollar volume, and the most traded instruments
include many funds. `tessera-trading-panel` can keep a universe to common stock.

**When the filter runs.** A panel may carry `security_types`, a map from entity to the vendor's type
label. With it, every universe built from the panel keeps common stock only. Without it nothing is
filtered, as before. A rule that asks for a filter on a panel without types is refused
(`security_types_missing`).

**What is left out** by default: ETFs, ETNs, depositary receipts (also of common shares), closed-end,
mutual and other funds, preferreds, warrants, units and rights. Vendor spellings such as `CS`, `ADRC`
or `Common Stock` are recognised. A missing or unrecognised label is `unknown`, and is also left out.

| `UniverseRule` field | Effect |
|---|---|
| `security_type_policy` | `common_equity_only`, or `all` for no filter |
| `allowed_security_types` | Your own list, instead of a policy |
| `excluded_security_types` | Types to take away. To drop only ETFs, combine it with the policy `all` |
| `unknown_security_type` | `exclude`, `include` or `refuse` (`security_type_unknown`) |
| `weighting_policy` | `dollar_volume` (default) or `equal` |

**What is recorded.** `Universe.to_json()` has `security_type_policy` (`not_applied` when no filter
ran), `security_type_rule`, `excluded_by_security_type` with a count for each type,
`excluded_by_security_type_total` and `weighting_policy`. The counts are of names that were eligible in
every other way. Look at the `unknown` count first: a large one means the types do not fit the panel.

**Weights are not market-cap weights.** `dollar_volume` weighs members by mean trailing dollar volume,
which favours heavily traded names over large ones. The same weights make the benchmark that labels
are measured against. `equal` keeps the same members. `market_cap` is refused, because the panel has
no market cap known at the decision time.

**Limit.** A vendor states a type once, as last known. The map has no `known_at`, so it can hold what
was only learned after a session, and it can be wrong.
See [security types from the master](trading-security-master.md#security-types-for-a-universe).

```sh
tessera trading panel universe --panel panel.json --security-types types.json --session 2026-01-05
```

It prints one session's members, weights and counts. `--security-type-policy`, `--allow-security-type`,
`--exclude-security-type`, `--unknown-security-type` and `--weighting` set the rule.

## Name descriptors and the EDGAR SIC field

`tessera-trading-descriptors` is a library that describes each name as it was known at one
`as_of`: market cap, sector, beta, book-to-market, earnings-to-price, and gross, operating and
net margin. It adds no command, connector, route or agent tool, and its numbers are not gate
verdicts. It reads EDGAR company facts, dated links from a security to its company, and a panel
or dated price and return rows, and uses only rows with `known_at` at or before the `as_of`. A
later filing, restatement, price or identity change never alters an earlier result.

A descriptor that cannot be computed is empty with a reason (`missing_shares`, `price_stale`,
`revenue_not_positive` and so on), never zero; a name without a usable SIC code has the sector
`unmapped`. Every such name is listed, and a report gives the covered share of each descriptor by
calendar year.
The [package README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-descriptors/README.md)
has the exact rules.

Sectors come from SIC codes. Since version 4 the EDGAR submissions connector writes one
`edgar.filer_sic` row per filer and download, and the connector package maps a code to its
standard division. The SEC file states only the filer's *current* code, so the row is known from
the download on. For earlier dates, supply dated SIC codes in the identity records; otherwise the
sector is `unmapped` there.

## Read surfaces

[Read surfaces](trading-read-surfaces.md) covers plan seals, split locks, plan validation and the vendor
archive. [Trading API, MCP tools and commands](trading-api-and-mcp.md) covers the module summary, the
inspection views and the dry-run preview.

## Deployment settings for a panel

A multi-year panel is larger than the defaults allow. Before the first full panel run, set:

| Setting | Where | Value |
|---|---|---|
| `TESSERA_MAX_ARTIFACT_BYTES` | control **and** worker environments, the same value | `34359738368` (32 GiB; the default is 8 GiB) |
| `TESSERA_MAX_PROJECT_ARTIFACT_BYTES` | control environment | above 32 GiB, with room for every artifact the project keeps (default 32 GiB) |
| `TESSERA_MAX_SEGMENT_STORE_BYTES` | control environment | room for every monthly segment of every adopted cut (default 64 GiB). A new segment past the cap is refused with `segment_store_full` |
| Worker disk | each worker host | free space for the staged inputs, the stage's scratch and its outputs together. A worker's own `max_input_bytes`, `max_output_bytes` and `max_scratch_bytes` must allow them too |

If only one side has the larger artifact limit, the lower one applies and the run fails late. See
[large artifacts](large-artifacts.md) for the limits and the control host's disk, and
[research data](research-data.md) for the segment store.

## Not built yet

These parts of the framework are not implemented. The framework itself orders them after what
this module ships:

* a transformer forecaster trained on market data (only a synthetic
  [skeleton](#market-model-skeleton) ships) and the scenario sampler;
* decision-focused learning;
* randomized limit offsets, the fill hazard model and cost-prior shrinkage;
* a broker connection: execution is paper only;
* a `live` gate through core: a live request is refused with `live_mode_not_available`;
* FX, intraday and international expansion.

## Clients

The [mobile app](mobile-app.md) has a read-only view of the module's status, the security master's records
and proposals, and the vendor archive. The desktop app and the web interface have no Trading view; their
administration pages list modules and experiments. No app places an order or decides a proposal; the security master CLI can still approve policies and resolutions.

## Migration numbers

| Schema | Change |
|---|---|
| 99 | Research modules, experiments, attempt ledger, data requests (one migration; renumbered at merge from 94) |
| 100 | Platform storage references, upload records, licence policies |
| 103 | External snapshot files, cut verifications, sealed-window releases (three new tables); holdout claims can be `voided` and carry their release; attempt programmes carry slice labels |

These tables are core's generic research-module, experiment, ledger and data-request tables:
none is named for Trading, and the Trading packages have no schema of their own (their data are
dated-row files under the operator's data root). They are additive, create no rows, and stay
empty until a module is enabled, so they are inert when Trading is absent. Schema 103 also rebuilds
the holdout-claims table and keeps its rows. They cannot be made
conditional: migrations are one linear, contiguous chain (`migrate_database` walks every
version, a database is the same shape on every instance, and the modules, experiments and
ledger are core features that other research modules use too). The cost of an unused instance is
a handful of empty tables.

A database migrates through the contiguous chain, one version at a time. The schema fingerprints
are recorded in `tests/test_schema_fingerprint.py` (append, never edit).

ADR numbers: 0192 research modules, 0194 experiments, 0199 research connectors and dated
rows, 0341 attempt ledger, 0245 platform storage.
