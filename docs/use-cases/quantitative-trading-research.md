# Quantitative trading research

How to build a point-in-time equity research workflow with the optional Trading packages: dated data,
descriptors, filing events, a walk-forward baseline, robustness checks and a paper day you can repeat.

> **Research, backtest and paper only.** Tessera has no live order path and no broker connector.
> Nothing here sends an order, and nothing here is investment advice. A good backtest or paper result
> does not predict future returns.

## Who this is for

- Quantitative researchers who want each backtest tied to the data that was known at the time.
- Teams that need a count of what was tried, not only of what worked.
- Data engineers who need restatements, delistings and missing values to stay visible.

It is not for anyone who wants to execute trades. That is out of scope.

## The scenario

You want to know whether a simple cross-sectional ranking holds up on history, and whether adding
company descriptors or filing activity would be worth testing. Four mistakes would spoil the answer:

| Mistake | What Tessera gives you |
|---|---|
| Using a value before it was published | Rows with a `known_at` time, and cuts fixed at one `as_of` |
| Dropping companies that failed | Final returns, exclusion lists and a share limit that refuses the run |
| Trying many settings and reporting one | A declared list of configurations and an attempt ledger |
| Looking at the holdout early | Sealed windows that refuse reads, the owner's included |

## What ships, and how you reach it

Everything is optional and off until the owner enables the Trading module. Check this table before you
plan around a part:

| Part | Form in v0.167.0 | Status |
|---|---|---|
| [Dated rows, ingests and cuts](../research-data.md) | API, `tessera data` commands, MCP tools | Available; only the owner runs them |
| [Security master](../trading-security-master.md) | API, commands, MCP tools | **Experimental: not fit for research use yet** |
| [Name descriptors](../trading-module-v1.md#name-descriptors-and-the-edgar-sic-field) | Python library | No command, route or tool |
| [Filing event features](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-events/README.md) | Python library | No command, route or tool |
| [Strategy run, check and score](../trading-strategy-runbook.md) | Commands | Available with a reference ridge model |
| [Resampled replay](../trading-module-v1.md#real-versus-resampled-replay) | Python function | A diagnostic, not a gate verdict |
| [LightGBM diagnostics](https://github.com/blankenshipz/tessera/blob/main/workloads/trading-diagnostics-lightgbm/README.md) | Workload and library | Synthetic data only |
| [Paper day](../trading-strategy-runbook.md#one-paper-day-in-one-command) | Command | Refuses the reference strategy today; see [step 8](#8-evaluate-a-paper-day) |

## Prerequisites

- Python 3.11 or newer and a source checkout. There is no published package.
- A separate instance is the simplest start: [a standalone Trading instance](../trading-standalone-instance.md).
- Your own market data, with the right to use it. Tessera ships none. SEC EDGAR data is public, but the
  SEC requires a User-Agent with a contact address.
- For campaign stages: a [worker](../worker-deployment.md) on a host you trust with licensed data.

## Walkthrough

### 1. See it work on synthetic data first

This replays a packaged synthetic scenario twice, checks the ledger and needs no instance. Install the
packages from the root of a checkout, in the environment that holds `tessera-control`:

```sh
pip install ./packages/tessera-trading ./packages/tessera-trading-book \
    ./packages/tessera-trading-execution
python -m tessera_trading_execution.cli execution replay --example --verify
```

The output ends with a list of checks, each `passed`, including that a second run is equal. See
[paper execution](../trading-paper-execution.md).

### 2. Create the instance and enable the module for data

Follow [a standalone Trading instance](../trading-standalone-instance.md), steps 1 to 3. Then enable the
module in `data_only` mode, so that you can load data before there is a plan
([onboard data before any plan](../trading-standalone-instance.md#onboard-data-before-any-plan-verified)).

Installing a package never enables it. The owner approves an enable proposal that names the exact
module digest and config. Then check the instance without changing it:

```sh
python -m tessera_trading.operator_cli doctor --state-dir <state>
```

`readiness` stays blocked in `data_only` mode. That is expected before a plan is locked; see also
the known issue in [step 5](#5-lock-the-plan-before-you-look).

That guide installs only core and `tessera-trading`. Later steps here use more packages, and those
packages depend on others. None is published, so install them together from the same checkout, into
the same environment:

```sh
pip install ./packages/tessera-connector-edgar ./packages/tessera-trading-historicaldata \
    ./packages/tessera-trading-panel ./packages/tessera-trading-forecast \
    ./packages/tessera-trading-book ./packages/tessera-trading-securitymaster \
    ./packages/tessera-trading-strategy \
    ./packages/tessera-trading-stress ./packages/tessera-trading-descriptors \
    ./packages/tessera-trading-events ./packages/tessera-trading-tournament \
    ./packages/tessera-trading-snapshot
```

The security master (step 4) and the strategy commands (step 6) need the first seven. Resampled replay
(step 7) also imports `tessera-trading-stress`, and `paper day` (step 8) needs the tournament and
snapshot packages. The descriptors and filing-event libraries are used from Python.

### 3. Load dated data and cut it

Each row records the time it describes and the earliest time it could have been known. A correction
adds a release and replaces nothing. An agent may propose an ingest or a cut; the owner runs it by its
digest.

```sh
tessera data propose-cut CONNECTOR --as-of <instant> --mode vintages --event-bound <day>
tessera data execute REQUEST_ID --expected-request-digest DIGEST
tessera data export REQUEST_ID
```

These commands also need `--owner-header FILE`. Use `--mode vintages`: the default, `latest`, keeps only
the newest release, and the strategy refuses it (`latest_mode_forbidden`). Bound every cut before the
window you intend to seal. [Research data](../research-data.md) covers connectors, limits and large cuts.

### 4. Resolve who each security is

A ticker is not an identity: companies rename, merge and delist, and tickers are reused. The
[security master](../trading-security-master.md) keeps dated listings, ticker intervals, company links
and delistings, and answers every question as of a time:

```sh
tessera trading secmaster status
tessera trading secmaster universe --on 2015-06-30 --as-of 2016-01-01T00:00:00Z
tessera trading secmaster review list
```

**Treat it as experimental.** Its own guide lists open problems with vendor ticker mixing, merger terms
and company-level identity. Every answer is labelled experimental, and core refuses its data in a gate
stage (`experimental_input_refused`). Use it to inspect data and find questions, not to support a result.

Uncertain endings go to a review queue for the owner. Builds and approvals are safe to retry over the API
with the same idempotency key; see [trading data decisions](../trading-data-decisions.md).

**Describe the names.** `tessera-trading-descriptors` computes market cap, sector, beta,
book-to-market, earnings-to-price and margins as of a time, from company facts, identity links and
prices. A value it cannot compute is empty, with a reason, and never zero. A coverage report gives the
share of names covered in each calendar year; read it before you use a descriptor.

One trap: the SEC file states only a filer's **current** industry code. The connector dates it from the
download, so earlier dates have the sector `unmapped` unless you supply dated codes.

**Count the filings.** `tessera-trading-events` counts SEC filings by form type and 8-K item in trailing
windows, and the days since the last one. It counts events; it does not read or judge the text. State the
coverage of your download, because rows alone cannot show that a download stopped early. A feature the
rows cannot support is null with a reason, which is different from a real zero.

### 5. Lock the plan before you look

Write down the target, universe size, costs, exclusion limits, kill conditions and every configuration
you will try. Lock it as an experiment and point the module at it
([steps 4 and 5](../trading-standalone-instance.md#4-lock-a-plan-verified)). A locked plan can also seal
a range of days: reads that could reveal them are then refused, for the owner too.

Then ask for a verdict on the setup:

```sh
python -m tessera_trading.operator_cli readiness --state-dir <state>
```

**Known issue in v0.167.0 and v0.168.0, fixed after them.** In those releases the readiness check
expects database schema 103, but their databases are at schema 104, so `readiness` reports the schema
check as blocked and exits 1, whatever else is set up. Upgrade, or read the other checks in its report.
Do not downgrade or restore an older database to satisfy this one check. The check now reads the
expected schema from the installed `tessera-control`.

### 6. Run a walk-forward baseline

The strategy package has a deliberately simple reference model, a ridge on price features. Its purpose
is a first number to compare others with.

```sh
tessera trading strategy --state-dir <state> check --inputs inputs
tessera trading strategy --state-dir <state> run --inputs inputs --outputs outputs
tessera trading strategy --state-dir <state> check --inputs inputs --outputs outputs
```

The [runbook](../trading-strategy-runbook.md) covers the inputs directory, the spec, the stage image,
the campaign and the score. Read `exclusions.json` before the returns. If too many outcomes are missing,
the run is refused; do not raise the limit after seeing a result.

You can also bring [forecasts made elsewhere](../trading-strategy-runbook.md#forecasts-made-elsewhere),
LightGBM ones included. The run checks the files' digests, times and names. It cannot check that the
model saw no later data, so review the producer yourself.

A score made today is a walk-forward baseline, **not a gate result**:
[what a score means today](../trading-strategy-runbook.md#what-a-score-means-today) lists the checks
that do not apply yet.

### 7. Try to break the result

- **Real versus resampled replay.** `run_resampled_replay` plays the book on the real tape and on many
  copies with blocks of sessions rearranged, and builds the forecasts again for each copy. It reports a
  flag: `overfit`, `fragile` or `none`. No flag does not mean the policy is good, and about one honest
  policy in twenty is in the upper tail by chance. You supply a forecaster that works from the opens
  alone; the reference ridge does not.
- **LightGBM diagnostics.** This asks whether an objective that rewards persistence beats simply
  smoothing the scores. You register the study and record its digest before you run it. It runs on
  synthetic panels only and refuses other data (`not_synthetic`). It says nothing about a market or your
  strategy; use it to test the method.
- **Stress and evaluation views.** The [module page](../trading-module-v1.md#what-ships) lists the
  packages for fault injection, factor controls and forecast calibration.

None of these is a gate verdict. Record what you looked at in the attempt ledger: a diagnostic you read
is still something you tried.

### 8. Evaluate a paper day

`tessera trading strategy paper day` runs one decision session from data cut to reconciled simulated
fill: freeze, forecast, commit, plan, guard, fill, reconcile. It is built to be repeatable:

- The same command with the same inputs prints the same bytes and writes nothing new.
- Changed inputs are refused (`day_inputs_changed`), never overwritten.
- A day interrupted after its commit resumes from the committed forecast.
- Every mode but `paper` is refused.

Two facts decide how you may use it now:

1. **It refuses the reference strategy today.** Paper steps need a passed gate score and a passed holdout
   claim under one locked plan. The holdout must stay sealed, so there is no such claim. Do not open the
   holdout to try the command.
2. **It replays recorded data.** The cut already holds the next session's open. Each record says
   `"data_timing": "recorded"`. It is not a forecast committed before the outcome.

Until you have a qualified model, use the synthetic replay of step 1 and the dry-run preview, which is
read-only and also uses synthetic data:

```sh
tessera trading preview --state-dir <state>
```

The [runbook](../trading-strategy-runbook.md#one-paper-day-in-one-command) has the full command,
the refusals and how to deal with [an unfinished day](../trading-strategy-runbook.md#an-unfinished-day).

## What gets recorded

| Record | Lets you answer |
|---|---|
| Dated rows, with download custody | What did the source say, and when could we have known it? |
| Cut manifest and digest | Exactly which rows did this run see? |
| Locked plan | What did we commit to before the result? |
| Run files and their digests | Which settings, forecasts, costs and exclusions gave these returns? |
| Campaign receipt and score | Are the scored bytes the ones the stage wrote? |
| Attempt ledger | How many things did we try? |
| Paper-day record | What was forecast, planned, cut by the guard and filled in simulation? |

## What you decide

- Which data you may use, and where it may go. Licence labels are declarations; Tessera refuses
  licensed inputs on providers that are not your own, but it does not check your contract.
- Each ingest, cut, security-master build, policy and review item.
- The plan, its limits and its kill conditions, before the run.
- When, if ever, to spend the single holdout opening.
- Whether to stop. A baseline that fails is a useful result.

## Limits

- No live orders, no broker connection. A request for live mode is refused.
- Fills are idealised: every order fills in full at the open. Market impact and borrowing are not modelled
  in the strategy run.
- The security master is experimental, so a real-data result that rests on it needs that caveat.
- The [market model skeleton](../trading-module-v1.md#market-model-skeleton) has no trained weights, runs
  on synthetic panels only and claims no skill.
- Keep vendor rows, forecasts, returns and scores private. See
  [what is never uploaded](../trading-strategy-runbook.md#what-is-never-uploaded).
- [Not built yet](../trading-module-v1.md#not-built-yet) lists the rest.

## Next step

1. Run step 1. It uses synthetic data and needs no instance.
2. Read the [Trading module](../trading-module-v1.md) and the
   [operator guide](../trading-operator-guide.md), then create a standalone instance.
   [Trading in the clients](../trading-clients.md) shows the same records on desktop, web and mobile.
3. Missing a data source? [Research data](../research-data.md) describes connectors, and
   [Contributing](../../CONTRIBUTING.md) explains how to propose one.

To let an agent propose the next experiment, see
[autonomous research agents](autonomous-research-agents.md). For other domains, see
[physical AI, materials and simulation](physical-ai-materials-and-simulation.md).
