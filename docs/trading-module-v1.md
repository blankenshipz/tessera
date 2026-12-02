# Trading module v1 (research and paper only)

The Trading module is an optional research module (ADR 0192). v1 is **research and paper
only: it places no orders and ships no broker connector.** It adds no money-moving path.

## What ships

| Piece | Where |
|---|---|
| Research modules, manifest v2 | core (ADR 0192) |
| Experiments, attempt ledger, `tessera_stats` | core and `packages/` (ADR 0194, 0201) |
| Connector kit, dated rows, data API | core (ADR 0199) |
| Plan experiment format, walk-forward and leakage checks | `packages/tessera-trading` |
| HistoricalData.net wrappers and archive layout | `packages/tessera-trading-historicaldata` |
| Security master (**experimental**, gated; see below) | `packages/tessera-trading-securitymaster` |
| Pluggable research-data storage, R2 provider | core, `packages/tessera-storage-cloudflare-r2` |
| Platform storage, licensed-data guards | core (ADR 0245) |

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

## Licensed data

Trading data is **licensed** (labels `historicaldata-net-license`, `secmaster-derived`).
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

## Migration numbers

| Schema | Change |
|---|---|
| 93 | **Reserved** for the retry-budget change (ADR 0236). Not part of this change. |
| 94 | Research modules, experiments, attempt ledger, data requests (one migration) |
| 95 | Platform storage references, upload records, licence policies |

A database must reach 93 (the retry-budget change deployed first) before it can migrate to 94
and 95. On a main that already has 93, rebase these commits and re-record the schema
fingerprints for 94 and 95 (`tests/test_schema_fingerprint.py`, append, never edit).

ADR numbers: 0192 research modules, 0194 experiments, 0199 research connectors and dated
rows, 0201 attempt ledger, 0245 platform storage.
