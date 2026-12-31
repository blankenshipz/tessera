# Trading API, MCP tools and commands

The optional Trading module has three read-only surfaces. Each one is an HTTP route, an MCP tool
and a `tessera trading` command that give the same answer:

- the **summary**: what is installed, how fresh the vendor data is, the paper posture and the
  kill switch;
- the **inspection views**: results of the research packages on fixed synthetic inputs, and the
  paper tournament seasons recorded on the instance;
- the **dry-run preview**: the book workflow played on a named synthetic scenario.

The desktop, web and mobile clients show the same answers in their
[Trading workspace](trading-clients.md).

Trading is research only. No Trading package has a broker connection or order code, and nothing
here can place an order. The module itself is described in [Trading module v1](trading-module-v1.md);
credentials and MCP setup are in the [API and MCP quickstart](api-mcp-quickstart.md).

## Routes, tools and commands

| Route | MCP tool | Command |
| --- | --- | --- |
| `GET /trading/summary` | `tessera_trading_summary` | `tessera trading summary` |
| `GET /trading/inspect/diagnostics/prereg` | `tessera_trading_diagnostics_prereg` | `tessera trading inspect diagnostics-prereg` |
| `GET /trading/inspect/diagnostics/timing-ic` | `tessera_trading_timing_ic` | `tessera trading inspect timing-ic` |
| `GET /trading/inspect/diagnostics/persistence` | `tessera_trading_persistence` | `tessera trading inspect persistence` |
| `GET /trading/inspect/evaluation` | `tessera_trading_evaluation` | `tessera trading inspect evaluation` |
| `GET /trading/inspect/stress` | `tessera_trading_stress_summary` | `tessera trading inspect stress` |
| `GET /trading/inspect/parity` | `tessera_trading_parity_report` | `tessera trading inspect parity` |
| `GET /trading/inspect/shiftbench` | `tessera_trading_shiftbench_report` | `tessera trading inspect shiftbench` |
| `GET /trading/inspect/tournament/seasons` | `tessera_trading_tournament_seasons` | `tessera trading inspect tournament-seasons` |
| `GET /trading/inspect/tournament/seasons/{season_id}` | `tessera_trading_tournament_rankings` | `tessera trading inspect tournament-rankings <season_id>` |
| `GET /trading/preview` | `tessera_trading_preview` | `tessera trading preview [scenario]` |

### Parameters

| Parameter | Where | Meaning |
| --- | --- | --- |
| `mode` | all | `paper` or `dry_run`. The default is `paper`, and `dry_run` for the preview. |
| `execute`, `place_orders` | all | Exist only to be refused: anything but false asks for live execution. |
| `allow_live`, `live`, `live_execution`, `live_trading`, `place_order`, `submit_order`, `submit_orders` | routes and MCP tools | Exist only to be refused: anything but false asks for live execution. |
| `limit`, `offset` | inspection, preview | The page; see [Pagination](#pagination). |
| `season_id` | one season | 1 to 64 lowercase letters, digits, `-` or `_`, starting with a letter or digit. |
| `scenario` | preview | A named scenario; the default is `baseline`. |

No route or tool takes a path, and none returns one. The commands also take `--state-dir` (the
instance's state directory; default `$TESSERA_STATE_DIR`, then the current directory) and `--json`
(one JSON object instead of text). Only `tessera trading summary` takes `--operator-config`.

### Examples

```sh
curl --fail-with-body -H "Authorization: Bearer $(cat /private/path/agent.token)" \
  "http://127.0.0.1:8765/trading/inspect/parity?limit=1"
```

```sh
tessera trading summary --state-dir /private/path/trading-state
tessera trading inspect stress --state-dir /private/path/trading-state --json
tessera trading inspect tournament-rankings season-example --limit 10
tessera trading preview tight_limits --json
```

An MCP client calls the tool with the same parameters as arguments, for example
`tessera_trading_preview` with `{"scenario": "price_shock", "limit": 20}`.

## Permission

- **Routes** need an agent credential with the `data:read` scope, or a human of the instance.
- **MCP tools** need `data:read` and are declared with the `read` action. They are registered only
  when the credential holds that scope and the Trading module is enabled. Each tool is annotated
  `readOnlyHint: true`, `destructiveHint: false` and `openWorldHint: false`.
- **Commands** run locally against the state directory, with the operator's own file access. They
  use no credential and do not call the control service.

## Mode and live execution

Every answer carries both of these fields:

```json
{
  "mode": "paper",
  "live_execution": {
    "status": "disabled",
    "reason": "Trading is research only: no Trading package has a broker connection or order code, so only paper and dry_run modes exist."
  }
}
```

`mode` repeats the mode you asked for and does not change the result. The preview is the
exception: it accepts `paper` but always answers `dry_run`. `live_execution.status` is always
`disabled`; no setting changes it.

A request for live execution is refused, not answered as paper. `mode=live`, `execute` and
`place_orders` all count as one. A route also refuses the query parameters `allow_live`, `live`,
`live_execution`, `live_trading`, `place_order`, `submit_order` and `submit_orders` unless they are
false. Repeating a parameter does not hide a live request. An MCP tool refuses the same names when
they are given as arguments, including a spelling with `-` in place of `_`, such as
`submit-order`. Any other argument name a tool does not declare is refused by the Tessera MCP
server before the tool runs.

## Refusals

A refused route answers with a `detail` text and a stable `code`:

```json
{
  "detail": "mode_invalid: mode must be paper or dry_run",
  "code": "mode_invalid"
}
```

| Status | Code | When |
| --- | --- | --- |
| 401 | `unauthorized` | There is no valid credential. |
| 403 | `forbidden`, or a route-access code | The credential may not read research data. |
| 409 | `live_execution_refused` | The request asks for live execution. |
| 409 | `mode_invalid` | `mode` is not `paper` or `dry_run`. |
| 409 | `trading_module_disabled` | The Trading module is not enabled on this instance. |
| 409 | `scenario_unknown` | Preview only: `scenario` is not one of the named scenarios. |
| 422 | `invalid_request` | `limit`, `offset` or `season_id` is malformed. |

Credentials are checked first, so a caller without them gets 401 or 403 whether or not Trading is
enabled. The live-execution and mode check comes next, then the module, then the scenario. A
refusal never repeats the refused value.

**MCP tools** refuse `live_execution_refused`, `mode_invalid` and `scenario_unknown` themselves,
without calling the control service. The result is an error whose content adds `allowed_modes` and
`live_execution` to `code` and `detail`.

**Commands** print that same object to standard error and exit with 2. They also exit with 2 when
the module is off, printing the `trading_module_disabled` message as text, and when an argument is
malformed, such as a `--limit`, `--offset` or `season_id` that is out of range or badly formed.
Otherwise they exit with 0, whatever the answer's health, state or readiness.

## State values

An inspection view or preview that has no result still answers with status 200. Its `state` says
why, `items` is empty and `report`, where the view has one, is null.

| `state` | Applies to | Meaning |
| --- | --- | --- |
| `ok` | all | There is a result. |
| `not_installed` | all | An optional package is absent; `missing_package` names it. |
| `not_configured` | tournament | The instance has no research-data configuration. |
| `config_invalid` | tournament | The research-data configuration cannot be used. |
| `season_not_found` | one season | There is no such season under the configured data root. |
| `refused` | tournament | The record cannot be trusted or read. `problem` is the ledger's own reason code, or `ledger_unreadable`. |

In the list of seasons, each item has its own `state`, `ok` or `refused`, so one damaged ledger does
not hide the others.

## Pagination

Every inspection view and the preview return their rows in `items`, with a `page`:

```json
{"total": 20, "limit": 10, "offset": 0, "next_offset": 10}
```

`limit` is 1 to 100 (default 50) and `offset` is 0 or more. Pass `next_offset` as the next `offset`
until it is null. `report` is the same on every page. The list of seasons looks at no more than
1000 season directories; `truncated` is true when there are more. The summary has no pages.

## Where the figures come from

| Surface | Source | `evidence` |
| --- | --- | --- |
| Summary | installed packages, the instance's configuration, and vendor manifest file times | none |
| Diagnostics, evaluation, stress, parity and shiftbench | one small, seeded synthetic input, fixed in the code | `synthetic` |
| Preview | one seeded synthetic tape for each scenario | `synthetic` |
| Tournament | season ledgers under the operator's configured data root | `live_paper_descriptive` |

Synthetic results use illustrative settings and say nothing about a real strategy. A caller cannot
change their inputs. Each study is computed once in a process and then kept, so the first call can
take several seconds. Only one study runs at a time.

## Summary

The answer has `health`, `issues`, `packages`, `plugins`, `vendor_data`, `posture` and
`kill_switch`, besides `mode`, `live_execution` and `generated_at`. This is a shortened example:

```json
{
  "mode": "paper",
  "generated_at": "2026-01-05T12:00:00Z",
  "health": "ok",
  "issues": [
    {"severity": "info", "code": "kill_switch_not_configured", "subject": "kill_switch"}
  ],
  "packages": [
    {"name": "tessera-trading-stress", "state": "not_installed", "version": null}
  ],
  "vendor_data": {"config": "configured", "contents_read": false, "sources": []},
  "posture": {"execution": "paper_only", "module_enabled": true, "plan": "locked"}
}
```

- **`health`** is `attention` when any issue is a `warning`, else `ok`.
- **`packages`** has a `state` for each Trading package: `installed`, `source_only` (importable but
  not an installed distribution, so it has no version) or `not_installed`.
- **`plugins`** lists the module's plugins, with an `error` for one that failed to load.
- **`vendor_data.sources`** has one entry for each Trading connector. `custody_tier` is `public`,
  `experimental`, `licensed` or `unknown`, from the connector's declared licence label. Any tier but
  `public` is handled as licensed. If such a source is configured with another data class, `problem`
  is `custody_tier_mismatch` and its archive is not looked at.
- **`freshness`** is the age of the newest manifest file in the configured archive, not of the data
  in it. No manifest or data file is opened. Its `state` is `ok`, `not_configured`,
  `no_local_archive`, `refused`, `missing`, `unreadable` or `manifest_missing`.
- **`posture.plan`** is `locked`, `none`, `no_trading_extension` or `unreadable`.
- **`kill_switch.state`** is always `not_configured` from the route and the tool, because no instance
  setting names a switch. It means the state is not known here, not that trading is safe. The
  operator can check a switch locally:

```sh
tessera trading summary --operator-config /private/path/operator.json
```

  That command answers `engaged`, `disengaged` or `unknown`.

## Inspection views

Every view has `mode`, `live_execution`, `package`, `state`, `missing_package`, `evidence`, `note`,
`page` and `items`. All but the list of seasons also have a `report`. The tournament views add
`problem`. For example, `tessera trading inspect parity --limit 1 --json` prints the following
(`note` and the digest are shortened):

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "package": "tessera-trading-parity",
  "state": "ok",
  "missing_package": null,
  "evidence": "synthetic",
  "note": "...",
  "page": {"total": 2, "limit": 1, "offset": 0, "next_offset": 1},
  "report": {"panel_digest": "<64 hex>", "panel_seed": 24, "verdict": "not_run"},
  "items": [
    {
      "model": "reference",
      "sessions": 80,
      "pairs_compared": 674,
      "missing_pairs": 0,
      "max_abs_difference": 0.0,
      "train_serve_equal": true,
      "rerun_equal": true
    }
  ]
}
```

| View | `items` | `report` |
| --- | --- | --- |
| `diagnostics-prereg` | grid cells | the illustrative pre-registration and its digest |
| `timing-ic` | rank IC by lead, beside random rankings | the stale-score IC |
| `persistence` | IC, turnover, cost and break-even IC of each objective | digests and settings |
| `evaluation` | the three fixed views, in report order | cohorts, factor controls and relative skill |
| `stress` | resampled paths and injected faults | failures and the settings the result depends on |
| `parity` | training against serving forecasts of two built-in models | the panel's digest and seed |
| `shiftbench` | what each contestant loses by adapting | digests and the case that was run |
| `tournament-seasons` | seasons, with day and contestant counts | none |
| `tournament-rankings` | contestants by mean daily score, with eligibility | the season and its verified hash chain |

### What is partial

Four views have `report.verdict: "not_run"`. They show the figures that were computed, but they are
not a record and cannot be used where one is required.

| View | Not run | Why | Full run |
| --- | --- | --- | --- |
| `persistence` | the smoothing control and its cut rules | too slow for a request | `tessera trading diagnostics persistence` |
| `parity` | decision flips, perturbations and the tabular control | too slow for a request | `tessera trading parity run` |
| `shiftbench` | the planted shifts and the elimination rules | too slow for a request | `tessera trading shiftbench run` |
| `evaluation` | any gate | the panel is too small and its factor windows are shortened, so it is descriptive only | none |

The stress view covers the package's small reference engine only. It is evidence about the test
harness, not about any other guard or strategy, and its `report.gate_verdict` is always false.

### Tournament seasons

Seasons are read from the `tournament` directory of the data root in the instance's research-data
configuration, and from nowhere else. Ledgers are opened read-only and links are not followed. The
rankings are descriptive: they decide nothing, and nothing is registered, committed, voided or
scored. Contestants with equal scores share a `rank`; one without a score has a null `rank`.

## Dry-run preview

| Scenario | What it shows |
| --- | --- |
| `baseline` | Ordinary inputs, limits and cost. |
| `tight_limits` | Low position, sector and turnover limits. |
| `high_cost` | The baseline at five times the cost. |
| `stale_inputs` | The last session's inputs are too old, so the envelope holds the book. |
| `price_shock` | One held name falls 35% in the last session, so the risk guard cuts it. |

The preview has the fields of an inspection view, plus `scenarios` (the names above). `items` are
the names in the last session. This example is shortened and its numbers are rounded:

```json
{
  "mode": "dry_run",
  "package": "tessera-trading-book",
  "state": "ok",
  "evidence": "synthetic",
  "report": {
    "scenario": "baseline",
    "session": "2021-02-26",
    "risk": {"names_held": 14, "gross": 1.0, "cash": 0.0, "guard_interventions": []},
    "turnover_cost": {"cost_bps_per_side": 10.0, "last_turnover": 0.098, "last_cost": 0.0002},
    "constraints": [],
    "readiness": {
      "ready": false,
      "reason": "A synthetic preview can never enter a season.",
      "checks": [
        {"check": "locked_plan", "status": "not_run", "detail": "a preview has no locked plan"}
      ]
    },
    "orders_placed": 0
  },
  "items": [
    {
      "symbol": "SYN00",
      "sector": "sector_0",
      "decision": "retain",
      "previous_weight": 0.117,
      "target_weight": 0.106,
      "trade": -0.011,
      "participation": 0.0013
    }
  ]
}
```

- **`decision`** is `entry`, `retain`, `exit` or `not_held`. `trade` is the target weight less the
  previous weight.
- **`constraints`** lists the limits that acted, each with a `status` of `bound`, `mandatory_trim`,
  `relaxed` or `unresolved`.
- **`readiness.checks`** each have a `status` of `pass`, `fail`, `not_run` or `not_installed`.
- **`readiness.ready`** is always false and **`orders_placed`** is always 0. The tape is synthetic,
  and a preview has no locked plan or replay ledger, which a season needs.

## Read-only guarantee

- Every route is a `GET`. No surface takes an `Idempotency-Key`, and none writes state, events or
  result files. The commands do not record a skipped module activation in the audit log. SQLite
  can still create its own `-wal` and `-shm` side files beside a database that it reads.
- Nothing is proposed, locked, registered, scored or approved, and no order is made.
- Vendor archives are listed only for their manifests' modification times. No vendor file is opened.

Tests: `tests/test_trading_summary.py`, `tests/test_trading_inspection.py` and
`tests/test_trading_preview.py`. `tests/test_trading_api_docs.py` checks this page against the code.

## See also

- [Trading in the clients](trading-clients.md): the same surfaces on desktop, web and mobile.
- [Trading read surfaces](trading-read-surfaces.md): gate, plan and vendor-archive state.
- [Trading operator guide](trading-operator-guide.md): status, doctor and readiness checks.
