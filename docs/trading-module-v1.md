# Trading module v1 (research and backtest only)

The Trading module is an optional research module (ADR 0192). v1 is **research and
backtest only: it places no orders, has no paper-trading engine and ships no broker
connector.** It adds no money-moving path.

## What ships

| Piece | Where |
|---|---|
| Research modules, manifest v2 | core (ADR 0192) |
| Experiments, attempt ledger, `tessera_stats` | core and `packages/` (ADR 0194, 0201) |
| Connector kit, dated rows, data API | core (ADR 0199) |
| Plan experiment format and split policy (the module) | `packages/tessera-trading` |
| Purged walk-forward, as-of and leakage checks, score binding, sealed-holdout checks | core (`research_split_checks`, `availability`, `score_terms`) |
| HistoricalData.net wrappers and archive layout | `packages/tessera-trading-historicaldata` |
| Security master (**experimental**, gated; see below) | `packages/tessera-trading-securitymaster` |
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

   Disable it the same way (`POST /modules/tessera.trading/disable`, then approve), or remove
   the distribution. Restart so the tool sets and routes follow.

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
`TESSERA_TEST_ABSENT_PACKAGES=tessera_trading,tessera_connector_edgar,tessera_connector_fred,tessera_storage_cloudflare_r2`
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

Plugins use only public interfaces: `ResearchDataStore.authorize(actor, level)` and
`.data_config()`, and `ControlClient.research_get` / `.research_post`. A plugin that fails to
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
* in core, a gate score whose producing attempt did not receive the pinned file as an input
  with that sha256 (`score_pinned_input_missing`). Stage code can also call
  `require_pinned_policy(plan, content)`, which refuses bytes that differ from the pin
  (`delisting_policy_digest_mismatch`); core does not run it for the stage.

What it does **not** prove: that the stage's code read or applied the policy. It proves only
that the plan names one owner-chosen policy by digest and that exactly that file was delivered
to the attempt that produced the scored output. Whether the returns honour it rests on the
stage code, which the platform does not inspect.

## Licensed data

Trading data is **licensed** (labels `historicaldata-net-license`, `secmaster-experimental`).
Three rules hold at every layer, and `tests/test_trading_licensed_guard.py` pins them:

1. It is never placed as `public`: placement classes come from the connector's declared
   label, and an unknown or unconfigured connector is refused.
2. It is never computed on Salad or any provider that is not the operator's own capacity:
   refused at submit, approve, reserve, dispatch, data tickets and workload routes, before
   any lease.
3. A licensed placement needs an owner-approved licence policy.

## Security master: experimental

The security master is **not fit for research use yet**: vendor ticker mixing, a single
pattern for merger terms and company-level identity are open. It stays behind the module
gate, and its README, docs, CLI help and API tags say it is experimental. Do not rely on its
universe or final returns for any result.

Enforced, not only said: every security-master API response, MCP result and CLI output
carries `"experimental": true` and a note, and its data carries the licence label
`secmaster-experimental`. Core refuses any label ending `-experimental` in a gate stage
(`experimental_input_refused`, at submit, approve and reserve, through lineage; a lineage that
cannot be read is refused too). Diagnostic stages may still use it. The identity, merger-terms
and ticker-mixing defects themselves are not fixed here; they wait on the owner.

## Migration numbers

| Schema | Change |
|---|---|
| 93 | **Reserved** for the retry-budget change (ADR 0236). Not part of this change. |
| 94 | Research modules, experiments, attempt ledger, data requests (one migration) |
| 95 | Platform storage references, upload records, licence policies |

These tables are core's generic research-module, experiment, ledger and data-request tables:
none is named for Trading, and the Trading packages have no schema of their own (their data are
dated-row files under the operator's data root). They are additive, create no rows, and stay
empty until a module is enabled, so they are inert when Trading is absent. They cannot be made
conditional: migrations are one linear, contiguous chain (`migrate_database` walks every
version, a database is the same shape on every instance, and the modules, experiments and
ledger are core features that other research modules use too). The cost of an unused instance is
a handful of empty tables.

A database must reach 93 (the retry-budget change deployed first) before it can migrate to 94
and 95. On a main that already has 93, rebase these commits and re-record the schema
fingerprints for 94 and 95 (`tests/test_schema_fingerprint.py`, append, never edit).

ADR numbers: 0192 research modules, 0194 experiments, 0199 research connectors and dated
rows, 0201 attempt ledger, 0245 platform storage.
