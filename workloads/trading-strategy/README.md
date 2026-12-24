# trading-strategy: one strategy run

A reviewed recipe, not a published image. One CPU stage reads point-in-time data cuts and a strategy
spec, and writes the periods file that core scores, with its cost legs, trial count and exclusions.
It ships no data and no result, places no orders, and makes no claim that a strategy earns anything.

**What is tested.** `tests/test_trading_strategy_workload_files.py` checks this recipe, and loads
`entry.py` from a directory laid out as the image is. Whole runs on synthetic data are tested in
`tests/test_trading_strategy_runner_synthetic.py`, outside the image. The test suite does not build
the image.

## Run

    /tessera/bin/run [--inputs /inputs] [--outputs /outputs] [--spec <file>]

`tessera_trading_strategy.runner` is the contract for both directories. In short:

| Input | Content |
|---|---|
| `strategy-spec.json` | the spec, unless `--spec` names another file |
| `<name>/dated-rows.json` and its rows | a cut; every such sub-directory is read, and all are joined |
| `security-master/` | optional: `vendor.jsonl`, `edgar.jsonl`, `review.jsonl`, `final-return-policy.json` |
| `final-returns.json` or `<name>/final-returns.json` | optional, synthetic data only, and not beside `security-master/` |
| `forecasts/` | conditional: only read, and then required, when the spec has a `forecast_source` |

| Output | Content |
|---|---|
| `periods.json` | the rows core scores: `{gross_return, period, turnover}` |
| `legs_buys.json`, `legs_sells.json`, `max_participation.json` | cost legs and participation |
| `trial_count.json` | the `trial_count` stage declaration |
| `exclusions.json` | every name and label left out, with the reason |
| `run.json`, `run_settings.json` | digests of the spec, panel, cuts and outputs; settings of the run |
| `forecasts.jsonl` | the forecast file of every decision session, one per line: `{content, name, sha256}` |
| `risk_controls.json` | conditional: only with `limits`, `envelope` or `guard` in the spec; what they did in each period |

A campaign stage must declare every file it writes, so declare `risk_controls.json` exactly when the
spec sets one of those three. The
[runbook](../../docs/trading-strategy-runbook.md#limits-envelope-and-guard) describes them.

The spec must set `max_excluded_label_share` and `max_unresolved_delisting_share`; neither has a
default. Above either, the run is refused and writes nothing.

On success it prints one JSON line with the digest of each returns file and exits 0. A refusal
prints `code: detail` on stderr and exits 2; bad arguments also exit 2. Any other exit is a defect.
Outputs that already exist are refused, never overwritten.

The process runs as user 65532. Mount the inputs read-only and readable by that user, and an
outputs directory it can write. It also needs a writable `/tmp` or `/tessera/work` for the
forecasts while it runs. It opens no connection: run it with `--network none`. Vendor data is
licensed, so real inputs and outputs stay on trusted hosts.

## What is in the image

`tessera_trading_strategy`, the six packages it declares, `tessera_stats`, and what those import:

- `tessera_control`, whole. Importing any of its modules imports its API. No server is started.
- `coordinator.py` and `facade.py` of `tessera_agent`, which `tessera_control` imports.
- `tessera_connector_edgar`, which the security master imports.
- the wheels in `requirements.lock`, with the versions and digests of `uv.lock`. The other
  dependencies of `tessera-control` (uvicorn, PyYAML) are not needed for a run and are left out.

A new import in any of these can need a new line in `Dockerfile`, `Dockerfile.dockerignore` or
`requirements.lock`. The last build step runs `--help`, which imports the runner and what it joins,
so most omissions fail the build. The security master is imported only when a run has one, and the
test loads it as well.

## Build (operator)

Run from the repository root. There is no default base. Use an official Python 3.12 image on Debian
bookworm, resolve it to its linux/amd64 digest (`docker buildx imagetools inspect <tag>`), and pass
it without the tag:

    docker build --platform linux/amd64 -f workloads/trading-strategy/Dockerfile \
      --build-arg STRATEGY_PYTHON_BASE=<repo>@sha256:<digest> .

The build refuses a base that is not digest-shaped, and another architecture, Python or Debian
release. Only the build uses the network, to fetch the locked wheels. Record the pushed image digest
with the base digest and the commit of this recipe.
