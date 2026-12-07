# A standalone Trading instance

A separate Tessera control instance that runs core plus the optional Trading module and
nothing else: no Salad provider and no other optional distribution. **This page describes the
trading module branch. Its schema numbers are not final until the branch is
merged: an instance created from this branch cannot be migrated across that merge.** Pin the
instance to one commit for a whole season (see [Pin one commit](#pin-one-commit-for-a-season)).

Every step below is checked by `tests/test_trading_standalone_instance.py`, except where a step
says it is not yet reachable. That test starts a fresh interpreter holding only core's `src`,
`packages/tessera-trading/src` and third-party libraries (every other optional distribution is
blocked) and drives a new state directory through the HTTP API. Run it by name:

```sh
.venv/bin/python -m pytest -p no:cacheprovider -q tests/test_trading_standalone_instance.py
```

**Current status: the test stops at step 4 with an expected failure (xfail).** A plan with a
`trading` extension can be created only while a module owns that extension (ADR 0194 section 1),
and enabling the module needs a locked plan, so a fresh instance cannot get from "installed" to
"enabled" through the API. Steps 1 to 3 pass. Steps 4 to 7 below show what the test runs once
that gap is decided; until then they are **not verified** and should not be relied on.

## 1. Install core and Trading from one commit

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

The test does not run `pip`. It reproduces what the install writes: a `dist-info` whose
`entry_points.txt` is built from `packages/tessera-trading/pyproject.toml`, so
`importlib.metadata` discovers the module the way it does after a real install.

## 2. Settings that are part of the instance

- **`TESSERA_TRADING_PLUGINS`.** Leave it unset (or set it to anything other than `off`, `0`,
  `false`, `no`, `disabled`). Set to one of those it stops core loading any Trading plugin at
  all; see [Trading module v1](trading-module-v1.md#optional-install-enable-disable). It is read
  at start.
- **Licensed-data guards.** They are unconditional. No setting, flag or environment variable
  turns them on or off; there is nothing to configure ([Platform storage](platform-storage.md)).
  A stage that sends a licensed-labelled input to a provider that is not registered here as the
  operator's own capacity is refused.
- **No Salad provider.** A provider is registered only from the operator's provider file. The
  example [`examples/trading-standalone.operator.example.json`](examples/trading-standalone.operator.example.json)
  has one operator-owned worker provider (`local_docker`) and no `salad_profiles`, Salad
  setting or plugin section. Replace `<worker-principal-id>` with the enrolled worker principal
  ([campaign providers](campaign-providers.md#self-hosted-provider)) and keep the file owner-only
  (`0600`).
- **Resources for larger stages.** These are operator settings, never plan settings:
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

The test checks, on the new state directory: the schema is at the latest version; the only
discovered research module is `tessera.trading`, not broken and not enabled; and no provider
whose id contains `salad` is registered.

To confirm the same on a running instance, use the existing read commands:

- `tessera modules list` and `tessera modules show tessera.trading` (or `GET /modules`,
  `GET /modules/tessera.trading`): the module is discovered and its enabled state.
- `tessera providers list --file /private/path/trading.operator.json`: the provider file's
  entries; there is no Salad section.
- `tessera admin provider-trust show` (or `GET /admin/provider-trust`): which providers may
  receive which data classes and licence labels ([provider trust](provider-trust.md)).

There is no read command for the licensed-data guards because there is no switch to read.

## 4. Lock a plan (not yet reachable on a fresh instance)

The test refuses an `EXAMPLE` and a `DRAFT` plan and would then lock a synthetic plan as the
owner: `POST /experiments` with a `trading` extension, then
`POST /experiments/versions/{id}/lock` with the `expected_content_digest`. On a fresh instance
the create is refused with `no active module owns the experiment extension namespace
'trading'`, and the test records an expected failure here. The module stays not enabled.

## 5. Enable the module (not yet verified)

Propose the enable with the locked plan as the module config and approve it as the owner, as
in [Trading module v1](trading-module-v1.md#optional-install-enable-disable):

```
POST /modules/tessera.trading/enable      {"config": {"experiment_ref": "rexp_<id>@<digest>"}}
tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
```

## 6. Run a campaign on the local worker (not yet verified)

The test submits a campaign pinned to the module (`module_id`, `module_digest`,
`config_digest`) with the plan and a gate experiment, one gate stage per plan test year, each
with that year's split lock and the plan's pinned delisting-policy file delivered as a stage
input. It runs the campaign to a terminal receipt with the test suite's in-process worker
harness and writes split locks directly, so this page gives no operator command for those two
parts.

## 7. Record a gate score bound to the receipt (not yet verified)

`POST /attempt-programs/{program}/scores` with only `periods` and `campaign_id`. The stored
score's binding carries the receipt's digests and the plan's content digest, and uses the plan's
scoring terms. Changed returns are refused with `score_output_unbound`; a `bps_per_turn` other
than the plan's is refused.

## Pin one commit for a season

An instance stays on one commit for a whole season. Install from `<season-commit>` only, do not
upgrade mid-season, and record the commit with the season's results. A gate-path fix that lands
after the season commit is chosen is not in that season; adopting it means a new instance and
a new season. Schema numbers on this branch are not final until it is merged.
