# Trading API, MCP tools and commands

The optional Trading module has three read-only surfaces. Each one is an HTTP route, an MCP tool
and a `tessera trading` command that give the same answer:

- the **summary**: what is installed, how fresh the vendor data is, the paper posture and the
  kill switch;
- the **inspection views**: results of the research packages on fixed synthetic inputs, and the
  paper tournament seasons recorded on the instance;
- the **dry-run preview**: the book workflow played on a named synthetic scenario.

The [risk and regime diagnostics](#risk-and-regime-diagnostics), [active risk limits](#active-risk-limits),
[policy and change history](#policy-and-change-history), [promotion readiness](#promotion-readiness),
[recent paper activity](#recent-paper-activity), [paper positions and exposure](#paper-positions-and-exposure),
[paper order and execution health](#paper-order-and-execution-health),
[paper performance and drawdown](#paper-performance-and-drawdown) and
[paper contestants and promotion readiness](#paper-contestants-and-promotion-readiness) are read-only too, and are served as HTTP routes only.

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

### Owner-only fields

Some diagnostics have fields for the instance owner only, such as locked-plan values, guard limits, the
reasons of abandoned days and record digests. Each section below names its own. The routes are `risk-regime`,
`risk-limits`, `policy-history`, `exposure`, `order-health`, `performance` and `contestants`, all under
`/trading/diagnostics/`.

- **The instance owner sees them on every client**: Desktop, Remote Web and direct calls alike. The owner is the
  root owner credential, or a human session that the root owner credential issued, with or without a project.
- **Everyone else gets the reduced view**, with `owner_only` or null in those fields. This includes enrolled people,
  every agent, whatever its scopes, and the approver of a [smoke credential pair](mcp-steering.md#credentials-from-a-smoke-grant-owner-run), which the
  root owner credential issues but which is not an owner. A credential issued below such an approver is treated the same.
- **The same rule covers these other reads that show the locked plan to the owner**: the plan and gate experiment
  routes, `GET /data/sealed-windows`, plan seals and split locks. One exception is by design: the principal that
  created a plan can also read that plan through the experiment routes.
- **Gate scores, score computes, holdout claims and proposed plans in the inbox** have the same owner, without that
  exception. They use null or leave the item out instead of `owner_only`; see
  [private plan references](trading-read-surfaces.md#private-plan-references).
- **The `X-Tessera-Automation` label is not needed for a read and grants nothing.** It is only recorded on
  decisions, some of which require it. An enrolled person who sends it still gets the reduced view. An
  agent or a smoke approver that sends it is refused with 403 `automation_label_not_owner`.
- **The module's config follows the same rule**, without the exception for a plan's creator. See the next section.

### Owner-only module config

The config of `tessera.trading` names the locked plan: `experiment_ref` holds the plan's id and content digest.
Only the instance owner, as defined above, sees the full config. Enrolled people, agents and smoke approvers
get a reduced one, also for a proposal they made themselves. The rule covers the module's config and the payloads of
module proposals, in the routes listed below. Gate scores, holdout claims and some other records have a similar rule of
their own, but a few records can still name the plan: see
[what the rule does not cover](#what-the-module-config-rule-does-not-cover).

```json
{
  "module_id": "tessera.trading",
  "config": {},
  "config_withheld": true
}
```

- **Only listed settings are shown.** For now that is `mode`, and only with the value `data_only`. Any other
  key or value, including one that a later version adds, and a config that cannot be read are withheld.
- **`config_withheld` is `true` when something was left out**, and is absent otherwise. A `data_only` config
  hides nothing, so everyone sees it in full and without the mark.
- **If the server cannot establish that the caller is the owner**, for example because the lookup fails, it
  returns the reduced config, even to the owner. Who may use a route does not change.
- **The rest of the record stays visible**: status, versions, revisions, checks, `module_digest`,
  `proposal_digest` and `config_digest`. Campaigns pin `config_digest`, and decisions need `proposal_digest`.
  `config_digest` does not contain the config, but it is a plain SHA-256 of it, without a salt: anyone who already
  has a plan reference can check whether the config names it.

| Where | What is reduced |
| --- | --- |
| `GET /modules`, `GET /modules/{module_id}` | `config` in `state` and in `pending_proposals` |
| `GET /modules/proposals`, `GET /modules/proposals/{proposal_id}` | `config`, also of decided proposals |
| Answers to enable, disable, configure, approve, reject, withdraw and delegated decisions under `/modules` | `config` |
| `GET /projects/{project_id}/modules` and the answer to `.../activate` | `config_json`, which is JSON text: `"{}"` when nothing may be shown |
| `GET /inbox`, `GET /projects/{project_id}/inbox` | `agent_text.config` of a module proposal, with the mark beside it in `agent_text` |
| The answer to `POST /inbox/{item_id}/decide` for a module proposal | `result.config` |

**Writes and replays.** A write stores the full config and only its answer is reduced. Repeating a request with
the same `Idempotency-Key` is reduced in the same way, also when the first answer was recorded before this rule
existed. To keep the stored config when you propose `enable` or `configure`, leave `config` out. Do not send a
reduced config back: a config that you send is proposed as the new one. If the stored config no longer matches
the installed schema, only the owner is told which values were refused.

**What does not change.** The stored config, its digests and everything that reads the config inside the server,
such as campaign admission and gate scoring. No database migration is needed (schema 107).

#### What the module config rule does not cover

The module config rule covers module configs and module proposals only. Other records name the plan too. Most of them
have a rule of their own, [private plan references](trading-read-surfaces.md#private-plan-references), which shows the
plan's id and digests to the instance owner only. It makes no exception for the plan's creator. Anyone else gets:

| Where | What anyone but the owner gets |
| --- | --- |
| `GET /attempt-programs/{program_id}/scores` and `.../scores/{score_id}`, and the answers to computing and recording a score | The `binding` of a gate score with null for the plan's id and digest, and `plan_ref_withheld: true` |
| `GET /attempt-programs/{program_id}/score-computes` | Null for the plan's digest, and `plan_ref_withheld: true` |
| `GET /projects/{project_id}/holdout-claims`, `GET /campaigns/{campaign_id}/holdout` and the claims in `GET /campaigns/{campaign_id}` | Null for the plan's id and digests in `statistic`, and `plan_ref_withheld: true` |
| `GET /campaigns/{campaign_id}/receipt`, when the receipt carries such a claim | The receipt without the id and digests of any private plan it binds, marked `plan_ref_withheld: true` |
| `GET /inbox`, `GET /projects/{project_id}/inbox` | No item for a proposed version of the plan, see [proposed private plans](owner-inbox.md#proposed-private-plans) |

Neither rule covers every record. Among others, these can still show the plan's experiment id, its content digest or
other details to people and agents who may read them:

| Where | What it can show |
| --- | --- |
| Campaign specs, and receipts without such a claim | The reference that the campaign binds, in `experiments` |
| Attempt programs and their attempts | The plan they name |
| `GET /approval-delegations/{delegation_id}`, its `/decisions`, and `GET /projects/{project_id}/delegation-escalations` | The plan they name |
| `GET /experiments/{experiment_id}` | To the principal that created the plan: the plan itself with its digest, and `module_refs`, which says whether a module's config names it |
| Errors about a plan that cannot be read, such as `plan_unresolvable` | The plan's experiment id, and sometimes version numbers. Refusals to compute or record a score say `[withheld]` instead of the id or digest |

The MCP tools that read these routes return the same. The module config rule also does not read text that people or
agents write: do not put a plan reference in a proposal's `rationale`. The configs of other modules are shown as
before, to everyone who can read modules.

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
| Risk and regime | the locked Trading plan, and the latest of those season ledgers | none |
| Active risk limits | the module's approved configuration, the locked Trading plan, and the sources of the summary | none |
| Policy and change history | the module's approved configuration, the locked Trading plan, and the stored module proposals and Trading plan versions | none |
| Promotion readiness | the module's approved configuration, and the latest of those season ledgers | none |
| Recent paper activity | the latest of those season ledgers | none |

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

## Risk and regime diagnostics

`GET /trading/diagnostics/risk-regime` says which paper guardrails are set on the instance, and what
its latest recorded paper season shows about them. It is a route only: it has no MCP tool and no
command. [Permission](#permission), [mode and live execution](#mode-and-live-execution) and the
[refusals](#refusals) are those of the summary route: credentials are checked first, then the mode and
live-execution arguments, then the module. It has no pages and writes nothing.

The answer has `guardrails`, `walk_forward_plan` and `latest_paper_run`, besides `mode`,
`live_execution` and `generated_at`. This is a shortened example with invented values, as the owner of an
instance reads it:

```json
{
  "mode": "paper",
  "guardrails": {
    "execution": "paper_only",
    "plan": "locked",
    "drawdown_cap": {"state": "not_configured", "value": null, "source": null},
    "max_position_weight": {"state": "configured", "value": 0.05, "source": "locked_plan"}
  },
  "walk_forward_plan": {"state": "planned", "start": "2015-01-01", "end": "2020-12-31", "test_years": [2019, 2020]},
  "latest_paper_run": {
    "state": "ok",
    "season_id": "season-example",
    "coverage": {"scheduled_days": 40, "scored_days": 10, "void_days": 2, "scored_share": 0.25},
    "regimes": {"state": "not_recorded", "regimes_covered": null},
    "drawdown": {
      "state": "recorded", "contestant_id": "contestant-example", "contestants_checked": 3, "contestants_without_drawdown": 0,
      "drawdown": 0.03, "drawdown_cap": 0.1, "headroom": 0.07, "breached": false
    }
  }
}
```

**A value that was not set or recorded is null, never 0.** The `state` beside it says why. A recorded
zero is a real value.

### Guardrails

`guardrails` repeats `live_execution`, and has the summary's `kill_switch` and its `posture.plan` as
`plan`. Each limit has a `state`, a `value` as a fraction of equity, and a `source`:

| Limit | Set by |
| --- | --- |
| `max_position_weight` | `portfolio.single_name_cap` of the locked Trading plan |
| `max_gross_exposure` | `portfolio.gross_exposure` of the locked Trading plan |
| `drawdown_cap`, `max_net_exposure`, `max_daily_turnover` | Nothing on an instance, so they are always `not_configured` |

`max_gross_exposure` is a **planned gross exposure**: the target that the locked plan sets, not a separate
maximum that something enforces. The clients label it that way; the field keeps its name for compatibility.

| Limit `state` | Meaning |
| --- | --- |
| `configured` | The limit is set, and `value` is its value. |
| `not_configured` | Nothing sets it, or no Trading plan is locked. It does not mean that a default applies. |
| `owner_only` | A plan is locked, but only the instance owner may read its values. |
| `unreadable` | The locked plan or this value in it could not be read. |

### Walk-forward plan

`walk_forward_plan` has the `start`, `end` and `test_years` of the locked plan. Its `state` is `planned`,
`no_plan`, `owner_only` or `unreadable`, and the other fields are null unless it is `planned`. It is a
plan, not evidence that any fold ran.

**Locked-plan values are for the owner only.** Any other reader, including an agent with `data:read`,
gets `owner_only` and nulls for the two plan limits and for the walk-forward plan.

### Latest paper run

The latest run is the started season whose ledger has the newest record. Seasons are found as in
[Tournament seasons](#tournament-seasons), and the hash chain of the one shown is verified first.

| `latest_paper_run.state` | Meaning |
| --- | --- |
| `ok` | A season was read. Single metrics in it can still be null. |
| `no_paper_runs` | No season has started. |
| `data_not_configured` | The instance has no research-data configuration. |
| `config_invalid` | The research-data configuration cannot be used. |
| `not_installed` | An optional package is absent; `problem` names it. |
| `refused` | The record cannot be trusted or read; `problem` is the reason code. |

In every state but `ok`, all metrics are null. These are ordinary answers with status 200.

- **`season_id`** and **`last_recorded_at`** name the season and the time of its newest record.
- **`unreadable_seasons`** counts seasons that could not be read; any of them could be newer than the one
  shown. **`truncated`** is true when there are more than the 1000 season directories that were checked.
- **`coverage`** counts sessions: `scheduled_days`, `scored_days` and `void_days`, with
  `first_scored_day` and `last_scored_day`. `scored_share` is scored over scheduled sessions.
- **`regimes`** always has the state `not_recorded` and a null `regimes_covered`. Paper seasons record
  sessions, not market regimes, so no regime coverage is claimed.
- **`drawdown`** is `recorded` only when a `fast_triggers` monitor result with a drawdown was recorded in the
  season ledger. Scoring a season does not record one, so it is normally `not_recorded`.
  - The latest check of each contestant is taken, and the contestant with the least headroom is shown as
    `contestant_id`. If any of those checks has no cap, the largest drawdown is shown instead. A breach
    always comes first. `contestant_id` is null if the check names no contestant.
  - `contestants_checked` counts the contestants with a check. `contestants_without_drawdown` counts those
    whose latest check gave no drawdown, for example because their equity was invalid; they cannot be
    compared. Checks that name no contestant count together as one.
  - `drawdown_cap` here is that check's own cap, not the guardrail above. `headroom` is the cap less the
    drawdown, and `recorded_at` is the time of the check.
  - `breached` is true when the check fired `max_drawdown` or when `headroom` is zero or less: a drawdown
    exactly at the cap is a breach. It is null when no drawdown was recorded, or when the check cannot say.

## Active risk limits

`GET /trading/diagnostics/risk-limits` says which mode the module runs in, which limits are in force, and
what is refused or needs attention now. It is a route only: it has no MCP tool and no command.
[Permission](#permission), [mode and live execution](#mode-and-live-execution) and the [refusals](#refusals)
are those of the summary route, checked in the same order. It reads no season ledger, has no pages and
writes nothing.

Besides `mode`, `live_execution` and `generated_at`, the answer has:

- **`posture`**: the same `state` (`data_only`, `paper` or `not_determined`), `plan`, `execution` and
  `detail` as in [promotion readiness](#promotion-readiness). `execution` is always `paper_only`.
- **`guardrails`**: the same as in the [risk and regime diagnostics](#guardrails), with the kill switch.
- **`policy`**: the locked Trading plan that the module's configuration names, as `experiment_id` and
  `digest`, the content digest of the locked version.
- **`notices`**: blocks first, then warnings, then information. Each has a `severity`, `code`, `subject` and
  `detail`.

| `policy.state` | Meaning |
| --- | --- |
| `configured` | A Trading plan is locked. Only the owner gets this state, with the two references. |
| `not_configured` | No plan is locked, or the locked plan has no Trading part. |
| `owner_only` | A plan is locked, but only the instance owner may read its reference. |
| `unreadable` | The configuration names a plan that cannot be read. |
| `not_recorded` | The plan is readable, but the configuration does not give a valid reference to it. |

In every state but `configured`, `experiment_id` and `digest` are null.

| `severity` | Notice codes |
| --- | --- |
| `block` | `kill_switch_engaged`, `custody_tier_mismatch`, `data_only`, `no_locked_plan`, `plan_unreadable`, `plan_without_trading` |
| `warning` | `kill_switch_unknown`, `mode_not_determined`, and the summary's other warnings about plugins and vendor data |
| `info` | `kill_switch_not_configured`, `data_not_configured` |

A `block` means that something is refused, and `detail` says what. An instance has no setting that names a
kill switch, so this route normally reports `kill_switch_not_configured`: the switch's state is not known
here, which does not mean that it is off.

## Policy and change history

`GET /trading/diagnostics/policy-history` says which Trading policy is in force, and lists the newest stored
changes of the module and its plans. It is a route only: it has no MCP tool and no command.
[Permission](#permission), [mode and live execution](#mode-and-live-execution) and the [refusals](#refusals)
are those of the summary route, checked in the same order: credentials first, then the mode and live-execution
arguments, then the module, which answers 409 `trading_module_disabled` when it is not enabled. It has no pages
and writes nothing.

This is a shortened example with invented values, as the owner of an instance reads it:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-04T22:00:00Z",
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "policy": {"state": "configured", "source": "module_config", "experiment_id": "exp-example", "digest": "..."},
  "kill_switch": {"state": "not_configured", "detail": "..."},
  "module": {
    "state": "recorded",
    "enabled": true,
    "revision": 2,
    "module_version": "0.1.0",
    "updated_at": "2026-03-04T14:00:00Z"
  },
  "history": {
    "state": "recorded",
    "plan_changes": "included",
    "total": 1,
    "truncated": false,
    "changes": [
      {
        "id": "...",
        "at": "2026-03-04T14:00:00Z",
        "kind": "module_configure",
        "status": "approved",
        "detail": "A change of the module's configuration or version was approved and applied.",
        "proposed_at": "2026-03-04T13:00:00Z",
        "actor": "human",
        "actor_id": "...",
        "configured_mode": "plan",
        "experiment_id": "exp-example",
        "version": null,
        "digest": "..."
      }
    ]
  }
}
```

- **`posture`** and **`policy`** are the same as in [active risk limits](#active-risk-limits).
- **`kill_switch`** is the same as in the [summary](#summary). **Kill switch changes are not stored**, so only its
  state now is reported, and no change in the list is about it.
- **`module`** is the module's stored state. Its other fields are null unless its `state` is `recorded`.
- **`history`** lists at most the 20 newest changes, newest first. `total` counts every change that the caller may
  read, and `truncated` is true when there are more than are listed.

| `state` | In `module` | In `history` |
| --- | --- | --- |
| `recorded` | The module's state is stored. | At least one change is listed. |
| `not_recorded` | No state is stored. | Not used. |
| `none_recorded` | Not used. | There is no change that this caller may read. |
| `restricted` | The caller may not read modules. | The same. `total` is null. |
| `unreadable` | The stored records could not be read. | The same. `total` is null. |

### Who sees what

- **Module state and module changes** need what `GET /modules/proposals` needs: a human of the instance, or an
  agent credential that also has the `modules:read` scope. Without it, both states are `restricted` and no change
  is listed. The module's config itself is [for the owner only](#owner-only-module-config).
- **Plan versions** are listed for the instance owner only. `plan_changes` is `included` for the owner and
  `owner_only` for everyone else, whose `total` leaves plan versions out. It does not say whether any exist.
- **`actor_id`, `experiment_id`, `version` and `digest`** are null for everyone but the owner.

### Changes

Each change is one stored record at its latest step. `at` is the time of the decision, or of the proposal while
it is not decided, and `proposed_at` is always the time of the proposal.

| `kind` | What changed |
| --- | --- |
| `module_enable`, `module_disable` | The module was to be enabled or disabled. |
| `module_configure` | The module's configuration or version was to change. |
| `plan_lock` | A version of an experiment that has a Trading part. |

| `status` | Meaning |
| --- | --- |
| `proposed` | Not decided yet. |
| `approved` | A module change was approved and applied. |
| `locked` | A plan version was locked. |
| `rejected` | It was rejected. |
| `withdrawn` | It was withdrawn before a decision. |
| `superseded` | It was closed because another change was approved first. |

- **`actor`** is the kind of account that decided, or that proposed while there is no decision: `human`, `agent`,
  `system` or `unknown`. It is not evidence that a person acted.
- **`configured_mode`** is the mode that an enable or a configuration change sets, `data_only` or `plan`. It is null
  for other changes, and when the stored configuration is not valid.
- The configuration itself and the rationale of a change are never returned.

## Promotion readiness

`GET /trading/diagnostics/promotion-readiness` says which mode the module runs in, and which promotion gates
the contestants of the latest recorded paper season pass, fail or have no record for. It is a route only: it
has no MCP tool and no command. [Permission](#permission), [mode and live execution](#mode-and-live-execution)
and the [refusals](#refusals) are those of the summary route, checked in the same order. It has no pages and
writes nothing.

**It approves nothing.** `eligible` describes the paper record only. Live execution is disabled on this
platform, and `live_approval` is always `none`.

This is a shortened example with invented values:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "live_approval": {"state": "none", "detail": "Live execution is disabled; no live approval exists."},
  "promotion": {
    "state": "blocked",
    "reasons": [{"effect": "blocks", "code": "every_contestant_blocked", "detail": "..."}]
  },
  "latest_paper_season": {
    "state": "ok",
    "season_id": "season-example",
    "promotable": true,
    "contestants_total": 1,
    "contestants": [
      {
        "contestant_id": "...",
        "label": "candidate",
        "state": "blocked",
        "scored_days": 10,
        "non_void_days": 10,
        "gates": [
          {"gate": "coverage", "state": "failed", "detail": "...", "value": 0.8, "required": 0.9, "recorded_at": null},
          {"gate": "drawdown", "state": "not_recorded", "detail": "...", "value": null, "required": null, "recorded_at": null}
        ]
      }
    ]
  }
}
```

### Mode

`posture.state` is read from the module's approved configuration and its locked plan:

| `posture.state` | Meaning |
| --- | --- |
| `data_only` | The configuration is data only: data can be loaded and no plan is locked. |
| `paper` | The configuration names a locked Trading plan, and that plan can be read. |
| `not_determined` | The configuration or its plan does not say. The mode is not guessed. |

`posture.plan` is the summary's `posture.plan`. No value or reference of the locked plan is returned, so every
reader gets the same answer.

### Overall state

`promotion.state` is `eligible`, `blocked` or `not_determined`. Each of its `reasons` has a `code`, a `detail`
and an `effect`: `blocks` stops promotion, and `unknown` means that something could not be determined. Any
`blocks` gives `blocked`; otherwise any `unknown` gives `not_determined`. Without a reason, at least one
contestant is eligible.

| Reason `code` | Effect | Meaning |
| --- | --- | --- |
| `data_only`, `plan_without_trading` | `blocks` | No usable Trading plan is locked. |
| `mode_not_determined`, `plan_unreadable` | `unknown` | The mode or the plan cannot be read. |
| `no_paper_runs`, `data_not_configured` | `blocks` | There is no paper record. |
| `config_invalid`, `not_installed`, `refused` | `unknown` | The paper record cannot be read or trusted. |
| `season_not_promotable` | `blocks` | The season's gate card names no primary comparison. |
| `no_contestants`, `every_contestant_blocked` | `blocks` | No contestant can be promoted. |
| `newer_season_possible` | `unknown` | Some seasons were not read, and one of them could be newer. |
| `gates_not_determined` | `unknown` | No contestant passes every gate, and for some a gate has no usable record. |

### Season and gates

`latest_paper_season` is chosen, verified and given a `state` and a `problem` as in
[Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. It counts
`scheduled_days`, `scored_days` and `void_days`, and its contestants by state. At most 25 contestants are
listed, eligible ones first; `contestants_truncated` says that there are more, and the counts cover all of
them. In every state but `ok`, these fields are null and the list is empty.

Every contestant has these six gates. Each is `passed`, `failed`, `not_recorded` or `not_determined`:

| `gate` | Read from | Passes when |
| --- | --- | --- |
| `primary_comparison` | the season's gate card | The card's primary comparison is the label or the id of this contestant and of no other. |
| `coverage` | the season's commitments | The covered share of the sessions that count is at least the tournament's rule. |
| `scored_sessions` | the season's daily scores | There are at least as many as the gate card's first planned look needs. |
| `drawdown` | the contestant's latest `fast_triggers` result | The drawdown is below that check's own cap, over at least two equity values, and the result is current. |
| `stop_monitors` | recorded monitor results | The latest `stop_monitor` result is `continue`, has observations and is current, no stop or rollback alarm was ever recorded, and the latest `fast_triggers` result did not fire. |
| `planned_test` | the contestant's latest `planned_test` result under this gate card | Its decision is `reject` (the test favoured the contestant), it has the observations that the first planned look needs, and it is current. |

**A gate without a record is `not_recorded`, never `passed`.** A contestant is `eligible` only when all six
gates passed and nothing outside its gates blocks promotion or is unknown. It is `blocked` when a gate failed.

The last three gates read recorded monitor results, and these rules keep an empty or old one from passing:

- **Observations.** Each result gives its count in `observations`; for `fast_triggers` that is the number of
  equity values. A stop result with none, or a drawdown check with fewer than two equity values, is
  `not_recorded`. A missing or invalid count is `not_determined`. `fast_triggers` results recorded before the
  count was added have none, so they do not pass: record a new check.
- **Age.** `recorded_at` is when the ledger recorded the result, and is null when a gate was read from none. A
  result is current when no session of the season was scored after it was recorded, by the order of the ledger's
  hash chain. An older result that would pass is `not_determined`, and `detail` says how many sessions were
  scored since. This shows when a result was recorded, not which sessions its author included.
- **Failures stand.** An old or uncounted result that fails its gate still fails it, until a newer result
  replaces it. A stop or rollback alarm is never replaced.

Scoring a season records no monitor or test result, and no command does. The last three gates are therefore
normally `not_recorded`, and no contestant is `eligible` until those results are added to the season ledger
with the contestant's id. A stop or rollback alarm that names no contestant of the season makes
`stop_monitors` `not_determined` for every contestant without an alarm of its own.

## Recent paper activity

`GET /trading/diagnostics/paper-activity` says what was last recorded in the latest paper season of the
instance. It is a route only: it has no MCP tool and no command. [Permission](#permission),
[mode and live execution](#mode-and-live-execution) and the [refusals](#refusals) are those of the summary
route, checked in the same order. It has no pages and writes nothing.

**It lists no orders or fills.** It reads only the season ledger, which records forecasts, outcomes, scores,
void sessions and interventions. An entry is a forecast that the ledger recorded for one contestant and one session.

A [paper day](trading-strategy-runbook.md#one-paper-day-in-one-command) writes its simulated orders and fills to
separate `paper-days` files beside the ledger. Four other routes read those files:
[paper order and execution health](#paper-order-and-execution-health) counts the orders,
[paper positions and exposure](#paper-positions-and-exposure) shows the book that they left,
[paper performance and drawdown](#paper-performance-and-drawdown) shows how that book has done, and
[paper contestants and promotion readiness](#paper-contestants-and-promotion-readiness) says which days are complete,
waiting, missing, abandoned or damaged.

This is a shortened example with invented values:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-04T22:00:00Z",
  "latest_paper_season": {
    "state": "ok",
    "problem": null,
    "season_id": "spring",
    "last_recorded_at": "2026-03-04T14:00:01+00:00",
    "unreadable_seasons": 0,
    "truncated": false,
    "contestants_total": 2,
    "scheduled_days": 60,
    "scored_days": 1,
    "void_days": 0,
    "entries_committed": 3,
    "missed_cutoffs": 1,
    "sessions_total": 2,
    "sessions": [
      {
        "trading_date": "2026-03-04",
        "state": "not_scored",
        "entries_committed": 1,
        "missed_cutoffs": 1,
        "contestants_scored": 0
      }
    ],
    "activity_total": 11,
    "activity": [
      {
        "seq": 11,
        "kind": "entry_missed_cutoff",
        "detail": "An entry arrived after the cutoff, so it does not count.",
        "trading_date": "2026-03-04",
        "contestant_id": "...",
        "contestant": "baseline",
        "recorded_at": "2026-03-04T14:00:01+00:00"
      }
    ]
  }
}
```

`latest_paper_season` is chosen, verified and given a `state` and a `problem` as in
[Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. In every state but
`ok`, the counts are null and both lists are empty.

- **Counts.** `contestants_total`, `scheduled_days`, `scored_days` and `void_days` describe the season.
  `entries_committed` and `missed_cutoffs` count its recorded entries. A contestant that sent nothing for a
  session has no record, so it is in neither count. `missed_cutoffs`, here and in `sessions`, counts only the
  missed cutoffs that the ledger recorded. `tessera trading strategy paper day` refuses a late forecast and
  leaves no record of it, so the count can be lower than the number of cutoffs that were missed.
- **`sessions`** has the latest 5 sessions with an entry, outcomes, a score or a void decision, newest first.
  `sessions_total` counts all of them. `state` is `scored`, `void` or `not_scored`.
- **`activity`** has the newest 10 ledger records, newest first, and `activity_total` counts all of them. `seq`
  is the record's place in the ledger, and `recorded_at` is the ledger's own time. `trading_date`,
  `contestant_id` and `contestant` (the label) are null when the record has none.

| `kind` | What was recorded |
| --- | --- |
| `season_registered`, `season_started` | The season was registered or started. |
| `contestant_added` | A contestant joined the season. |
| `entry_committed` | An entry was recorded before the session's cutoff. |
| `entry_missed_cutoff` | An entry arrived after the cutoff and does not count. |
| `outcomes_recorded` | The outcomes of a session were recorded. |
| `contestant_scored` | One contestant's entry for a session was scored. |
| `session_voided` | A session was voided on its data checks. |
| `monitor_result` | A monitor result was recorded; `detail` names which when it is a known one. The result itself is not repeated. |
| `daily_update` | A contestant's daily model update was recorded. |
| `other_record` | Another intervention was recorded. |

## Paper positions and exposure

`GET /trading/diagnostics/exposure` lists the open paper positions of each contestant in the latest paper season
of the instance, with the exposure of each book. It is a route only: it has no MCP tool and no command. Desktop,
Remote Web and the mobile app show it as [Paper positions & exposure](trading-clients.md#paper-positions--exposure). [Permission](#permission), [mode and live execution](#mode-and-live-execution) and the
[refusals](#refusals) are those of the summary route, checked in the same order. It has no pages and writes nothing.

**These are simulated books, not an account.** They come from the files that a
[paper day](trading-strategy-runbook.md#one-paper-day-in-one-command) leaves in `paper-days` beside the season
ledger. A mark is the value of the adjusted price tape at the open of that day's simulated fill. The tape is an index
that starts at 1.0 for each name, so a mark is **not a price in dollars**. It is not current either: nothing here is
marked again.

This is a shortened example with invented values, as the owner of an instance reads it:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-04T22:00:00Z",
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "latest_paper_season": {
    "state": "ok",
    "problem": null,
    "season_id": "spring",
    "last_recorded_at": "2026-03-04T14:00:01+00:00",
    "unreadable_seasons": 0,
    "truncated": false,
    "contestants_total": 1,
    "books_truncated": false,
    "books": [
      {
        "contestant_id": "...",
        "contestant": "baseline",
        "state": "recorded",
        "problem": null,
        "session": "2026-03-03",
        "marked_session": "2026-03-04",
        "unfinished_session": null,
        "price_basis": "adjusted_tape",
        "synthetic": false,
        "positions_total": 1,
        "positions_without_mark": 0,
        "gross_exposure": 6000.0,
        "net_exposure": 6000.0,
        "cash": 4000.0,
        "equity": 10000.0,
        "max_gross": {"state": "recorded", "limit": 0.8, "used": 0.6, "headroom": 0.2},
        "max_position_weight": {"state": "not_set", "limit": null, "used": 0.6, "headroom": null},
        "truncated": false,
        "positions": [
          {
            "symbol": "EXAMPLE",
            "side": "long",
            "quantity": 4800.0,
            "mark": 1.25,
            "notional": 6000.0,
            "cost_basis": null
          }
        ],
        "record_digest": "..."
      }
    ]
  }
}
```

- **`posture`** is the same as in [active risk limits](#active-risk-limits). `execution` is always `paper_only`.
- **`latest_paper_season`** is chosen, verified and given a `state` and a `problem` as in
  [Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. In every state but
  `ok`, `contestants_total` is null and `books` is empty.
- **`books`** has the first 20 contestants in the order they joined, and `books_truncated` is true when there are
  more. Contestants compete with separate books, so **no total over them is given**.

### A book

| `state` | Meaning |
| --- | --- |
| `recorded` | The newest completed paper day was read and verified. An empty `positions` with a `positions_total` of 0 is a book without open positions. |
| `no_paper_days` | The contestant has no completed paper day. |
| `damaged` | The newest day cannot be used, and `problem` says why. No earlier day is shown in its place. |

- **`session`** is the session that decided. **`marked_session`** is the next one, at whose open the simulated fill
  was made. For a damaged file, `session` is the date in the file's name.
- **`unfinished_session`** is a later day that was started, has no completed file and was not abandoned. The book is
  then the one from before that day.
- **`synthetic`** is what the day's record says about its own prices: true when they are made up.
- **`gross_exposure`** is the sum of the absolute notionals, **`net_exposure`** the sum of the signed ones, and
  **`equity`** is `cash` plus `net_exposure`. They are amounts in the same currency as `cash` and cover all positions,
  not only the listed ones. A total that needs a missing mark or missing cash is null, and
  `positions_without_mark` counts such positions.
- **`positions`** has at most 50 positions, the largest absolute `notional` first, and `truncated` is true when there
  are more. `quantity` is in units of the adjusted price tape, **not in shares**, and is negative for a short;
  `price_basis` is always `adjusted_tape` to say so. `notional` is `quantity` times `mark`, an amount like `cash`. A paper day stores no cost basis, so `cost_basis` is
  always null and no profit or loss is given.

| `problem` | Meaning |
| --- | --- |
| `day_folder_unreadable` | The contestant's folder cannot be read or is a link, or the contestant's id is not a SHA-256 digest, so no folder is looked for. |
| `day_folder_too_large` | The folder has more than 10,000 entries, so the newest day is not known. |
| `day_file_unreadable` | The newest day file cannot be read, or is a link or not a file. |
| `day_file_too_large` | The newest day file is larger than 16 MiB. |
| `day_record_damaged` | The file is not a completed paper day, or does not match its own digest. |
| `day_record_foreign` | The file is of another season or contestant. |
| `day_not_committed` | The season ledger has no committed entry of this contestant for that session. The ledger is read a second time before this is reported, so a day that finishes during the read is not. |
| `book_invalid` | The record is intact, but the book in it is not usable, for example because a symbol is empty or not valid text. |

Only the newest completed day is verified. Its digest shows that the file is intact, not who wrote it.

### Limits and who sees them

`max_gross` and `max_position_weight` are the guard limits that this day ran with, as fractions of equity. They are
not the locked plan's [guardrails](#guardrails). `used` is `gross_exposure`, or the largest absolute notional, over
`equity`. `headroom` is `limit` less `used`; below zero is a breach. When the two differ by no more than 1e-12, the
tolerance that the book guard also uses, the difference is float rounding and `headroom` is exactly 0: a book filled
exactly at its limit is not a breach. `limit` and `used` are never rounded.

| `state` | Meaning |
| --- | --- |
| `recorded` | The day ran with this limit. |
| `not_set` | The day ran without this limit. |
| `owner_only` | Only the instance owner may read guard limits. |
| `not_recorded` | There is no usable day, or its record does not give the limit. |

These limits and `record_digest` are for the instance owner only. Everyone else gets `owner_only` with null values,
and a null `record_digest`.

## Paper order and execution health

`GET /trading/diagnostics/order-health` says how the simulated paper orders of each contestant in the latest paper
season of the instance went. It is a route only: it has no MCP tool and no command. Desktop, Remote Web and the mobile app show it as
[Paper order & execution health](trading-clients.md#paper-order--execution-health).
[Permission](#permission), [mode and live execution](#mode-and-live-execution) and the [refusals](#refusals) are
those of the summary route, checked in the same order. It has no pages and writes nothing.

**No order was sent anywhere.** The orders are those that the simulated fill of a
[paper day](trading-strategy-runbook.md#one-paper-day-in-one-command) recorded in `paper-days` beside the season
ledger. That simulation fills every order in full at the open, so `partially_filled` and `unfilled` are normally 0.
This says nothing about how a real order would have been filled.

This is a shortened example with invented values, as the owner of an instance reads it:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-04T22:00:00Z",
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "latest_paper_season": {
    "state": "ok",
    "problem": null,
    "season_id": "spring",
    "last_recorded_at": "2026-03-04T14:00:01+00:00",
    "unreadable_seasons": 0,
    "truncated": false,
    "contestants_total": 1,
    "contestants_truncated": false,
    "contestants": [
      {
        "contestant_id": "...",
        "contestant": "baseline",
        "state": "recorded",
        "problem": null,
        "problem_session": null,
        "paper_days": 2,
        "paper_days_truncated": false,
        "days_without_orders": 1,
        "last_session": "2026-03-03",
        "last_fill_session": "2026-03-03",
        "unfinished_session": null,
        "synthetic": false,
        "orders": {
          "submitted": 3,
          "filled": 3,
          "partially_filled": 0,
          "unfilled": 0,
          "buys": 2,
          "sells": 1,
          "skipped": null,
          "blocked": null,
          "rejected": null
        },
        "guard_trimmed_days": 1,
        "guard_interventions": 1,
        "abandoned_days": 1,
        "abandoned_days_truncated": false,
        "recent_abandoned": [
          {
            "session": "2026-02-27",
            "reason": "the cut was lost",
            "reason_truncated": false,
            "record_digest": "..."
          }
        ],
        "record_digest": "..."
      }
    ]
  }
}
```

- **`posture`** is the same as in [active risk limits](#active-risk-limits). `execution` is always `paper_only`.
- **`latest_paper_season`** is chosen, verified and given a `state` and a `problem` as in
  [Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. In every state but
  `ok`, `contestants_total` is null and `contestants` is empty.
- **`contestants`** has the first 20 contestants in the order they joined, and `contestants_truncated` is true when
  there are more. Contestants compete, so **no total over them is given**.

### A contestant's orders

| `state` | Meaning |
| --- | --- |
| `recorded` | At least one completed paper day was read, and every file that was read was verified. |
| `no_paper_days` | The contestant has no completed paper day. It can still have abandoned ones. |
| `not_read` | The contestant has completed paper days, but the [limit of one answer](#how-much-one-answer-reads) left no room for the newest one. `paper_days` and all counts of orders are null, and `paper_days_truncated` is true. |
| `damaged` | A file that was read cannot be used. `problem` says why, and `problem_session` is the date in its name. |

**One file that cannot be used leaves the contestant without any figure**, because a count without that day would be
wrong. This differs from [paper positions and exposure](#paper-positions-and-exposure), which reads the newest day only.
Other contestants are not affected.

- **`paper_days`** is the number of completed days that were read, and every count of orders and of the guard is over
  these days. They are the newest 30, or fewer when their files exceed 32 MiB together or the
  [limit of one answer](#how-much-one-answer-reads) is reached. `paper_days_truncated` is true when there are older
  ones, which are neither counted nor checked.
- **`orders.submitted`** counts the orders that the days recorded. Each is `filled` (the filled quantity equals the
  order's quantity, but for float rounding), `partially_filled` or `unfilled`, and is one of `buys` or `sells`. A day
  that needed no trade has no orders and is counted in `days_without_orders`.
- **`orders.skipped`**, **`orders.blocked`** and **`orders.rejected`** are **always null: they are not recorded**. A plan
  can leave a name as it is, but that is not stored as an order. A day that is refused, for example by the kill switch
  or the capital cap, leaves no completed day, so refusals cannot be counted here.
- **`last_session`** is the newest completed day, by the session that decided. **`last_fill_session`** is the newest
  fill session in which an order was filled, and null when there is none in the days read.
- **`unfinished_session`** and **`synthetic`** (of the newest day) are as in
  [a book](#a-book).
- **`guard_trimmed_days`** counts the days whose plan the book guard changed, and **`guard_interventions`** all that
  the guard recorded. Not every intervention changes a plan. Each is null when a day does not say. What the guard did
  is not repeated.
- **`abandoned_days`** counts the days that were
  [given up](trading-strategy-runbook.md#an-unfinished-day), with the same limits as the completed ones, and
  `recent_abandoned` lists the newest 5. It is null, with `abandoned_days_truncated` true, when there are some and
  none was read.
- **Owner only.** `reason` (the operator's own words, cut after 500 characters), `reason_truncated` and both
  `record_digest` fields are null for everyone but the owner. A stored reason is never empty.
- **Latency is not reported.** A paper day records neither when an order was made nor when it was filled.

The `problem` codes of [a book](#a-book) apply to any file that is read, but `book_invalid` is not used. There are two
more:

| `problem` | Meaning |
| --- | --- |
| `day_orders_invalid` | The record is intact, but its orders are not usable: for example a quantity is not a number, more was filled than ordered, or the day's own count of orders differs. |
| `day_orders_too_many` | A day has more than 10,000 orders. A part of them would give a wrong count. |

### How much one answer reads

One request to this route, to [paper performance](#paper-performance-and-drawdown) or to
[paper contestants](#paper-contestants-and-promotion-readiness) reads at most **128 MiB** of day files, for all
contestants and all kinds of files together. The size of a file is checked before it is read, so the last file does not
exceed the limit either. This is enough for 10 contestants with 60 days of some 130 KiB each, about 75 MiB. Larger
seasons can reach the limit on the last two routes: with files of that size, 10 contestants at some 85 days each, or 20
at some 40 days.

- **The limit is shared fairly.** The next file read is always the one that leaves its contestant with the fewest bytes
  read of its kind (completed or abandoned). The order in which the contestants joined gives no advantage, and what one
  does not need goes to the others. Files are read from the newest on, and no older file is read in place of one that
  does not fit.
- **What is left out is always said**, by `paper_days_truncated`, `abandoned_days_truncated` and the state `not_read`.
- **A day that finishes during the request** can have a file that the ledger, read just before, does not know. The
  ledger is then read once more, and only the contestants with `day_not_committed` are read again; the others are
  read again only if the season changed. 16 of the 128 MiB are kept for this, so the first read uses at most 112 MiB.
- **A file counts with its size on disk**, also when a [record in memory](#records-kept-in-memory) stands in for
  reading it. So a first request and a later one leave out the same days.

These limits apply as well:

| Limit | Value | When it is exceeded |
| --- | --- | --- |
| One day file | 16 MiB | The file is not read and the contestant is `damaged`, with `day_file_too_large`. |
| Contestants in one answer | 20 | `contestants_truncated` is true. |
| Days of one contestant, this route | the newest 30 completed and 30 abandoned, and no further file of a kind once 32 MiB of it are read | `paper_days_truncated` or `abandoned_days_truncated` is true. |
| Days of one contestant, paper performance | 400 completed | `paper_days_truncated` is true and there is no curve. |
| Days of one contestant, paper contestants | the newest 400 completed or abandoned | `verification_truncated` is true. |

The last two routes also have `budget_reached`, which is true only when the 128 MiB are the reason.

### Records kept in memory

The server keeps compact records of verified day files in memory for all four routes that read them: at most 4096
records and 32 MiB together. A record leaves out the stage outputs that no route reads, such as the forecasts, and one
that would take more than 1 MiB is not kept. When a request reads the day files, it still opens and identifies each one,
and uses a file's record only if the file has not changed. When the memory is full, the least recently used records are dropped; their
files are then read and verified again, which takes longer but does not change an answer.

The server keeps two more things in memory, described [below](#season-ledger-readings): what it read from a season
ledger, and what these four routes made of the day files. Answers are the same as without them, except that while another program holds an exclusive lock on an unchanged ledger, a request can be answered from what was kept instead of waiting and reporting `ledger_unreadable`. Who may see what
is decided for each request.

**Files without a record are read and verified one at a time**, over all requests to these four routes, because a file
can take many times its size in memory while it is verified. Requests that come together while the server has no records,
such as after a restart, therefore share the work: a file whose record is kept is verified only by the first to need
it. Who may see what is decided for each request. A file with a record never waits. No record is kept of a file that is damaged, that changed within the
2 seconds before it was read, or whose record is too large. Every request that reads the day files reads and verifies
such a file again, one after the other, so many of them make the requests that come together slower.

Requests take turns for each file, in no fixed order and without a time limit. So a request that needs only a few files
without a record, such as one for the exposure, can wait while a larger request reads many. What one request may read is
bounded, so this is a delay and not a standstill.

#### Season ledger readings

The risk and regime, promotion readiness, recent paper activity, exposure, order health, performance and contestants
routes show the latest paper season. What they read from its verified ledger is kept, at most 1024 readings and 8 MiB
together, and used again without opening the ledger. A reading is used only while all of this holds:

- The ledger file is the same file, with the same size and times, and the `tournament` and season folders that hold it are the same folders.
- No journal or write-ahead file (`-journal`, `-wal` or `-shm`) is beside the ledger.
- No later cutoff in the season's schedule has passed, because whether a day counts for eligibility depends on the time.

A reading is kept only if nothing had changed for 2 seconds before the ledger was read and it was the same afterwards.
A failed read is not kept. Requests for the same reading that come together share one read if the ledger has been
unchanged for 2 seconds, and each gets its own copy. Otherwise the ledger is read and verified again.

#### What was made of the day files

The exposure, order health, performance and contestants routes also keep what they made of a season's day files, at
most 16 such results and 4 MiB together. A result is kept for one route, for the owner or for others, for one limit on
what may be read, with the limits of that route on days, files and reasons, and with what the ledger said. It is used again after one look at the season's folders, without
opening or reading a day file, and only if the season folder, `paper-days`, each contestant's folder and everything in
it are as they were. Links are not followed.

A result is kept only if nothing in these folders had changed for 2 seconds before the work began and they looked the
same after it. It is not kept when a file or folder could not be read. Requests that come together share one look only
if it began after they arrived, and they share the work of making a new result that can be kept. The server still reads
the Trading module's state and the promotion posture, checks authorization and sets `generated_at` on every request.

## Paper performance and drawdown

`GET /trading/diagnostics/performance` says how the simulated book of each contestant in the latest paper season of the
instance has done since it started. It is a route only: it has no MCP tool and no command. Desktop, Remote Web and the
mobile app show it as [Paper performance & drawdown](trading-clients.md#paper-performance--drawdown).
[Permission](#permission), [mode and live execution](#mode-and-live-execution) and the [refusals](#refusals) are
those of the summary route, checked in the same order. It has no pages and writes nothing.

**The amounts are simulated.** They come from the completed
[paper days](trading-strategy-runbook.md#one-paper-day-in-one-command) in `paper-days` beside the season ledger. The
marks are recorded values of the adjusted price tape, neither prices in dollars nor current. This says nothing about how
a live account would have done.

This is a shortened example with invented values, as the owner of an instance reads it:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-05T22:00:00Z",
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "latest_paper_season": {
    "state": "ok",
    "problem": null,
    "season_id": "spring",
    "last_recorded_at": "2026-03-05T14:00:01+00:00",
    "unreadable_seasons": 0,
    "truncated": false,
    "contestants_total": 1,
    "contestants_truncated": false,
    "contestants": [
      {
        "contestant_id": "...",
        "contestant": "baseline",
        "state": "recorded",
        "problem": null,
        "problem_session": null,
        "paper_days": 3,
        "paper_days_truncated": false,
        "budget_reached": false,
        "last_session": "2026-03-04",
        "marked_session": "2026-03-05",
        "unfinished_session": null,
        "missing_session": null,
        "synthetic": false,
        "starting_equity": 100000.0,
        "latest_equity": 104000.0,
        "cumulative_return_pct": 4.0,
        "max_drawdown_pct": 20.0,
        "winning_days": 2,
        "losing_days": 1,
        "flat_days": 0,
        "record_digest": "..."
      }
    ]
  }
}
```

Here the equity went from 100,000 to 110,000, 88,000 and 104,000, so the largest fall is from 110,000 to 88,000.

- **`posture`** is the same as in [active risk limits](#active-risk-limits). `execution` is always `paper_only`.
- **`latest_paper_season`** is chosen, verified and given a `state` and a `problem` as in
  [Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. In every state but
  `ok`, `contestants_total` is null and `contestants` is empty.
- **`contestants`** has the first 20 contestants in the order they joined, and `contestants_truncated` is true when
  there are more. Contestants compete, so **no total over them is given**.

### A contestant's results

| `state` | Meaning |
| --- | --- |
| `recorded` | The newest completed paper day was read and verified, so the latest equity is known. |
| `no_paper_days` | The contestant has no completed paper day. |
| `not_read` | The contestant has completed paper days, but the limit of one answer left no room for even the newest one. |
| `day_missing` | The ledger has a committed forecast for a session after the newest completed paper day, but no file says what became of that day. The latest equity is not known, so every figure is null. `missing_session` is the first such session. |
| `damaged` | A file that was read cannot be used, so every figure is null. `problem` says why, and `problem_session` is the date in its name. |

- **Names that end in `_pct` are percentages, not fractions**: 5.0 is 5%.
- **`starting_equity`** is the starting cash that the paper days record, and **`latest_equity`** the cash and positions
  at their marks after the newest completed day, as `equity` in [a book](#a-book). `marked_session` is the session of
  those marks, and `last_session` the session that decided.
- **`cumulative_return_pct`** is the change from the starting to the latest equity.
- **`max_drawdown_pct`** is the size of the largest fall from an earlier peak, with the starting equity as the first
  peak. It is never negative, and 0 means that the equity never fell below a peak.
- **`winning_days`**, **`losing_days`** and **`flat_days`** compare each day with the one before, and the first with the
  starting equity. A difference that is only float rounding is flat. Together they are `paper_days`.
- **`paper_days`** counts all completed days, also those that were not read. **`unfinished_session`** and
  **`synthetic`** (of the newest day) are as in [a book](#a-book).
- **Owner only.** `record_digest`, of the newest completed day, is null for everyone but the owner.

**All days or none.** The return, the drawdown and the three counts are given only when every completed day was read. A
curve with days missing could hide a loss or a peak, so otherwise these five are null, `paper_days_truncated` is true,
and only the equities and the number of days are given. This happens when a contestant has more than 400 completed
days, or when its days do not fit in what one answer may read; `budget_reached` is true for the second reason.

**A missing newest day.** Each day names the one before it, so a file that is missing before a later one breaks the
chain, but only the ledger shows that the newest file is missing. A later committed session that has no completed,
pending or abandoned file makes the contestant `day_missing`: an older equity is never given as the latest. This also
applies when the whole folder is gone. The file may have been removed, or the forecast was committed with
`tessera trading tournament commit` and never run as a paper day; these cannot be told apart, so it is not called
damaged. `paper_days`, `last_session` and `unfinished_session` then describe the files that are there. If the file was
removed, restore it from a backup. Only if the day was never completed, finish it or
[abandon it](trading-strategy-runbook.md#an-unfinished-day): abandoning a day that was completed would hide its result.
A later day that is pending is not missing: the figures up to `last_session` are given and
`unfinished_session` names it. An abandoned day left the book as it was, so it changes nothing.

One request reads at most 128 MiB of day files, as described in
[how much one answer reads](#how-much-one-answer-reads). For each contestant the newest day is read first and then all
the others together, or none of them. The next contestant is always the one that would have the fewest bytes read, so a
contestant whose days fit in an equal share always has its whole curve.

The `problem` codes are those of [a book](#a-book), where `book_invalid` can also mean that the starting cash is
missing or not the same on every day. There is one more:

| `problem` | Meaning |
| --- | --- |
| `day_chain_broken` | The day does not name the one before it by its digest, so a day file before it is missing or was replaced. It is checked only when every day is read. |

## Paper contestants and promotion readiness

`GET /trading/diagnostics/contestants` says where each contestant of the latest paper season of the instance stands:
whether its paper days are complete, waiting, missing, abandoned or damaged, and which
[promotion gates](#season-and-gates) it passes. It is a route only: it has no MCP tool and no command. Desktop, Remote
Web and the mobile app show it as
[Paper contestants & promotion readiness](trading-clients.md#paper-contestants--promotion-readiness).
[Permission](#permission), [mode and live execution](#mode-and-live-execution) and the [refusals](#refusals) are
those of the summary route, checked in the same order. It has no pages and writes nothing.

**It promotes and approves nothing.** Trading is paper only. `live_execution` is always disabled, `live_approval` is always
`none`, and every promotion state, `eligible` included, comes with `live_promotion`, whose `state` is always `disabled`.

This is a shortened example with invented values, as the owner of an instance reads it. `gates` has all six gates:

```json
{
  "mode": "paper",
  "live_execution": {"status": "disabled", "reason": "..."},
  "generated_at": "2026-03-05T22:00:00Z",
  "posture": {"state": "paper", "plan": "locked", "execution": "paper_only", "detail": "..."},
  "live_approval": {"state": "none", "detail": "..."},
  "promotion": {
    "state": "blocked",
    "summary": "No contestant can be promoted. Live promotion is disabled. ...",
    "reasons": [
      {"effect": "blocks", "code": "every_contestant_blocked", "detail": "Every contestant fails at least one gate."}
    ],
    "contestants_eligible": 0,
    "contestants_blocked": 1,
    "contestants_not_determined": 0,
    "live_promotion": {"state": "disabled", "detail": "..."}
  },
  "latest_paper_season": {
    "state": "ok",
    "problem": null,
    "season_id": "spring",
    "last_recorded_at": "2026-03-05T14:00:01+00:00",
    "unreadable_seasons": 0,
    "truncated": false,
    "contestants_total": 1,
    "contestants_truncated": false,
    "contestants": [
      {
        "contestant_id": "...",
        "contestant": "baseline",
        "state": "waiting_on_paper_day",
        "problem": null,
        "problem_session": null,
        "completed_days": 3,
        "abandoned_days": 1,
        "pending_days": 1,
        "missing_days": 0,
        "last_session": "2026-03-04",
        "last_abandoned_session": "2026-03-02",
        "unfinished_session": "2026-03-05",
        "missing_session": null,
        "last_entry_session": "2026-03-05",
        "last_entry_at": "2026-03-05T14:00:01+00:00",
        "days_verified": 4,
        "verification_truncated": false,
        "budget_reached": false,
        "record_digest": "...",
        "promotion": {
          "state": "blocked",
          "reasons": [
            {"effect": "blocks", "code": "scored_sessions", "detail": "3 scored; the first planned look needs 20."}
          ],
          "gates": [
            {"gate": "scored_sessions", "state": "failed", "detail": "...", "value": 3.0, "required": 20.0, "recorded_at": null}
          ],
          "live_promotion": {"state": "disabled", "detail": "..."}
        }
      }
    ]
  }
}
```

- **`posture`** is the same as in [active risk limits](#active-risk-limits). `execution` is always `paper_only`.
- **`latest_paper_season`** is chosen, verified and given a `state` and a `problem` as in
  [Latest paper run](#latest-paper-run), with the same `unreadable_seasons` and `truncated`. In every state but
  `ok`, `contestants_total` is null and `contestants` is empty.
- **`contestants`** has the first 20 contestants in the order they joined, and `contestants_truncated` is true when
  there are more.

### A contestant's status

`state` is the first of these that applies:

| `state` | Meaning |
| --- | --- |
| `damaged` | A file that was read, or the folder, cannot be used. `problem` says why, and `problem_session` is the date in the file's name. |
| `day_missing` | The ledger has a committed forecast for a session after the newest completed paper day, but no file says what became of that day, as in [paper performance](#a-contestants-results). `missing_session` is the first such session. No day file is then read. |
| `not_read` | There are completed or abandoned days, but the limit of one answer left no room for even the latest one. The counts are still given. |
| `waiting_on_paper_day` | The latest day was started and is not finished (`unfinished_session`), or there is no paper day yet. |
| `abandoned` | The latest day was given up by the operator (`last_abandoned_session`). |
| `active` | The latest day is completed. |

- **Counts.** `completed_days`, `abandoned_days`, `pending_days` and `missing_days` come from the names of the files and
  from the ledger, so they cover every day, also when not every file was read. A day is pending or missing only if it is
  later than the newest completed one. **A count that is not known is null, never 0**: when a contestant is `damaged`, its
  files cannot be relied on, so all four are null, and so is every other field that comes from the files.
- **`last_session`** is the newest completed paper day. **`last_entry_session`** and **`last_entry_at`** are the newest
  session with a committed forecast and when the ledger recorded it. They come from the ledger, so a damaged contestant
  has them too. They are null when it has no such entry.
- **`days_verified`** says how many completed and abandoned files were read and verified. `verification_truncated` is true
  when there are others, and `budget_reached` when the reason is the limit of one answer. Completed days must also name
  the day before them by its digest, as far as the files were read.
- **Owner only.** `record_digest`, of the newest completed day, is null for everyone but the owner. The reason of an
  abandoned day is not part of this answer; see [paper order and execution health](#paper-order-and-execution-health).

One request reads at most **128 MiB** of day files for all contestants together, and at most 400 files of one contestant,
the newest first. The limit is shared fairly and a part of it is kept for a second look at the ledger, as described in
[how much one answer reads](#how-much-one-answer-reads). Files of pending days are never opened.

The `problem` codes are those of [paper performance](#a-contestants-results), but `book_invalid` is not used: whether the
orders or the book of a day make sense is for the other routes to say.

### Promotion posture

The gates, the states and the reasons are those of [promotion readiness](#promotion-readiness), by the same rules:

- **`promotion`** at the top is for the whole season. Its `summary` is a plain sentence that always says that live
  promotion is disabled. The three counts cover all contestants, listed or not, and are null without a usable season.
- **Each contestant** has its own `promotion` with its `state` (`eligible`, `blocked` or `not_determined`), its six
  `gates` and its `reasons`: one for each gate that is not passed, with the gate's name as `code`, and then those that hold
  for the whole season or module, such as `data_only`. `reasons` is empty only when the state is `eligible`.

**The gates judge the season ledger only, not the day files.** A contestant that is `damaged` or `day_missing` can
therefore still be `eligible`. Read both: `eligible` does not mean that the paper-day files are in order.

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

Tests: `tests/test_trading_summary.py`, `tests/test_trading_inspection.py`,
`tests/test_trading_preview.py`, `tests/test_trading_risk_regime.py`,
`tests/test_trading_risk_limits.py`, `tests/test_trading_policy_history.py`,
`tests/test_trading_promotion_readiness.py` and `tests/test_trading_paper_activity.py`. `tests/test_trading_api_docs.py` checks this page against the code.

## See also

- [Trading in the clients](trading-clients.md): the same surfaces on desktop, web and mobile.
- [Trading read surfaces](trading-read-surfaces.md): gate, plan and vendor-archive state.
- [Trading operator guide](trading-operator-guide.md): status, doctor and readiness checks.
