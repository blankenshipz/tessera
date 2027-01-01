# Read surfaces for gate and trading state

These routes, MCP tools and CLI verbs let an operator or an agent see gate and
trading state that was previously visible only by reading the database: plan
seals, split locks and bindings, dry-run plan validation and the plan schema,
the HistoricalData vendor archive status, and the attempt ledger, N, scores and
holdout claims. The trading module itself is described in
[trading-module-v1.md](trading-module-v1.md). Split locks and bindings are
described in [gate-evidence.md](gate-evidence.md).
The Trading summary, risk and regime diagnostics, active risk limits, policy and change
history, promotion readiness, recent paper activity, paper positions and exposure, paper order and execution health, paper performance and drawdown, paper contestants and promotion readiness, inspection views and dry-run preview have their own page, [trading-api-and-mcp.md](trading-api-and-mcp.md).

None of these surfaces changes an outcome. They do not lock, seal, bind, claim,
spend or admit anything.

## Read-only guarantee

- Every route added here is a `GET`. The one exception is the dry-run validation
  `POST`, which sends a request body but does not store it.
- No surface takes an `Idempotency-Key` and none writes state, events, idempotency
  rows or files. The MCP tools are annotated `readOnlyHint: true`,
  `destructiveHint: false`.
- `tests/test_read_surfaces_audit.py` checks this. It inspects each new route's
  method, requires each new route to refuse a caller without credentials, and
  runs every new route and MCP tool against a fresh synthetic instance. It then
  compares a full SQLite `iterdump` from before and after the run, and the two
  must be identical.
- Authorization works the same way as for the existing reads. Tenant identity
  comes from the authenticated credential, and a request without credentials is
  refused with 401 or 403.

## Routes and MCP tools

| Surface | Route | MCP tool | Scope |
| --- | --- | --- | --- |
| Plan seals | `GET /projects/{project_id}/plan-seals` | `tessera_plan_seals` | `experiments:read` |
| Split lock | `GET /gate-evidence/split-locks/{lock_id}` | `tessera_split_lock` | `experiments:read` |
| Attempt split binding | `GET /gate-evidence/experiment-attempts/{attempt_id}/split-binding` | `tessera_attempt_split_binding` | `experiments:read` |
| Plan validation (dry run) | `POST /experiments/validate` (alias `/experiment-definitions/validate`) | `tessera_experiment_validate` | `experiments:read` |
| Plan schema | `GET /experiment-schema?namespace=` | `tessera_experiment_schema` | `experiments:read` |
| Vendor archive status | `GET /trading/data/historicaldata/archive-status` | `tessera_trading_historicaldata_archive_status` | `data:read` |

A human of the instance can call any of these routes, as with the existing
reads. An MCP tool is registered only when the credential holds its scope.
Workers are refused. `experiments:propose` on its own does not grant validation.
The two split reads also admit an enrolled agent holding `experiments:read`,
unlike the owner-only `GET /split-locks/{lock_id}` and
`GET /experiment-attempts/{attempt_id}/split-binding`. They apply the same
project filter, and a lock or attempt in another project is `not_found`. They
return the same payload, with one exception: only the instance owner gets the
split lock's `created_by_principal_id` and each leakage audit's `overlap_sample`
(the overlapping member keys). Any other reader, including an enrolled agent, gets the
lock without those two keys. The archive-status tool comes from the Trading plugin
and is not in the core manifest.

### Plan seals

Plan seals are the snapshots that locked plans pin as sealed inputs. The route
reports which project a seal belongs to by looking up the project that stores
the pinned snapshot.

```json
{
  "project_id": "proj_example",
  "state": "ok",
  "seals": [
    {
      "name": "sealed_holdout",
      "snapshot_id": "snap_example",
      "digest": "<64 hex placeholder>",
      "experiment_id": "rexp_example",
      "version": 1,
      "module_id": "<module id>"
    }
  ],
  "other_projects_sealed_count": 0,
  "withheld_sealed_count": 0,
  "refusal": null,
  "note": "a locked plan that pins no sealed snapshot (such as a waived holdout) seals nothing and is not listed"
}
```

- **Waived holdouts are not listed.** A plan locked with
  `sealed_holdout.seal_waiver` pins no sealed snapshot, so it has no entry in
  plan seals and adds to no count. Every response carries a fixed `note`
  saying so.

- **Count only for other projects.** A seal whose snapshot belongs to another
  project, or to no stored snapshot, is added to `other_projects_sealed_count`.
  The response never includes that seal's campaign, experiment or snapshot id,
  its name or its digest.
- **Withheld.** Some seals are in the caller's project but on a plan the caller
  may not read, such as a module-extension plan read by an agent rather than by
  its owner or creator. These are counted in `withheld_sealed_count` and are not
  listed.
- **Unreadable state.** The route returns HTTP 200 with `state: "unreadable"`,
  an empty `seals` list, zero counts and
  `refusal: {"code": "plan_seal_unreadable", "detail": "..."}` in these cases:
  - the seals cannot be computed;
  - a module hook fails;
  - two reads in the same snapshot disagree.

  The instance owner gets the refusal's detail with experiment ids replaced
  by "an experiment". Any other reader gets the fixed detail "the plan seals
  could not be read", which never names a module or a hook error. A plan seal that
  cannot be read is reported as unreadable, never as "no seals".

### Plan validation and schema

The validation request is `{"content": {<experiment plan or gate document>}}`.
The route checks the document against the experiment model and against each
extension's module model. The response is `{"valid": bool, "errors": [{"path",
"message"}], "digest", "note"}`:

- `path` is a dotted field path, for example `extensions.<namespace>.<field>`,
  or `""` when the error is about the whole document.
- `digest` is present only when the document is valid.
- `valid: true` does not mean the plan will lock or activate. It means the
  document's fields validate. Locking and module activation run further checks
  this dry run does not: the module's instance-config and activation hooks, such
  as a Trading plan's pinned sealed snapshot or `seal_waiver` and its pinned
  inputs. Every response carries a fixed `note` saying so.
- If a module fails while checking its extension (its hook or model raises
  something other than a field error), the answer is still HTTP 200 with
  `valid: false` and an error entry at `extensions.<namespace>` (or `""` for the
  final whole-document check) naming only the exception class.

Nothing is proposed or stored.

`GET /experiment-schema` returns `{"experiment": <JSON Schema>, "extensions":
[{"namespace", "module_id", "registered", "json_schema"}]}`. Pass `namespace` to
get one extension. An unknown namespace returns 404.

### Vendor archive status

The route checks a HistoricalData vendor archive against its manifests. The
response is `{"state": "ok" | "mismatch", "manifests": [...], "counts": {...},
"files": [...], "files_truncated": bool, "coverage": {...},
"symbols_csv": {"present": bool, "status": ...}}`:

- `files` lists each file whose status is not `ok`: `missing`,
  `digest_mismatch`, `outside_root`, `extra`, `invalid_name`, `invalid_entry`
  (no integer `bytes` or no well-formed `sha256`), `unreadable` or
  `special_file` (a FIFO, socket or device). Each entry gives the expected
  and actual SHA-256 and byte counts. At most 1000 are listed; past that,
  `files_truncated` is true. `counts` always covers every file.
- `symbols_csv` says whether the vendor's lifecycle table `symbols.csv` is at the archive root.
  Without it the archive is a partial sample, even when `state` is `ok`;
- `coverage` gives, for each dataset, the number of files, rows and symbols and
  the first and last date.

Configuration and safety:

- The route and the tool take **no path**. They read only the `local_root` that
  the operator set in `research-data.json`:
  `{"connectors": {"trading.historicaldata.archive": {"settings": {"local_root":
  "/absolute/placeholder/path"}}}}`. They never echo that root back.
- Names must use only letters, digits, `.`, `_`, `-` and `/`, be 1 to 255
  characters, be relative and have no empty, `.` or `..` segment. A manifest
  entry or file on disk whose name fails this is `invalid_name`. It is never
  read, and its name is not echoed: `path` is a placeholder
  (`<manifest>#entry-<n>` or `#unnamed-<n>`).
- A manifest entry reached through a symlink is reported as `outside_root` and
  is never read.
- Malformed content never fails the read. A manifest that cannot be read or
  parsed is `invalid` with a fixed `problem` text. A file that cannot be read,
  or a CSV that cannot be parsed, is `unreadable`. No exception text or
  absolute path reaches the output.
- The output contains only relative file names, hashes and counts, never row
  values.
- The route refuses with 409 in these cases:
  - `trading_module_disabled`: the trading module is not enabled. In that case
    the MCP tool is not registered either. Credentials are checked first, so a
    caller without credentials gets 401 or 403 whether or not trading is on.
  - `archive_not_configured`, `archive_missing`, `archive_unreadable` or
    `manifest_missing`: the archive is not set up or cannot be listed.
  - `archive_status_busy`: another status read is running. Only one runs at a
    time in each process.
- Each read hashes the whole archive, so a read can be slow for a large archive.

## CLI verbs

Each verb sends one request and prints the JSON response. The owner verbs
authenticate with `--owner-header <file>`.

| Verb | Request |
| --- | --- |
| `tessera experiments plan-seals --project-id <id>` | `GET /projects/{id}/plan-seals` |
| `tessera experiments split-lock <lock_id>` | `GET /gate-evidence/split-locks/{lock_id}` |
| `tessera experiments split-binding <attempt_id>` | `GET /gate-evidence/experiment-attempts/{id}/split-binding` |
| `tessera experiments validate <file or ->` | `POST /experiment-definitions/validate` (dry run) |
| `tessera experiments schema [--namespace <ns>]` | `GET /experiment-schema` |
| `tessera ledger programs` | `GET /attempt-programs` |
| `tessera ledger program <program_id>` | `GET /attempt-programs/{id}` |
| `tessera ledger budget <program_id>` | `GET /attempt-programs/{id}/budget` (includes N as `n_trials`) |
| `tessera ledger attempts <program_id>` | `GET /attempt-programs/{id}/attempts` |
| `tessera ledger scores <program_id>` / `score <program_id> <score_id>` | `GET /attempt-programs/{id}/scores` / `.../scores/{score_id}` ([private plan references](#private-plan-references)) |
| `tessera ledger score-computes <program_id>` | `GET /attempt-programs/{id}/score-computes` (recorded gate computes, ADR 0344) |
| `tessera ledger holdout-claims --project-id <id> [--partition-digest <d>]` | `GET /projects/{id}/holdout-claims` |
| `tessera ledger campaign-holdout <campaign_id>` | `GET /campaigns/{id}/holdout` |
| `tessera trading historicaldata-status <archive-path> [--state-dir <dir>]` | local only; no control-plane call |

- **Ledger cursor.** The `ledger` program verbs accept `--as-of-cursor` to read
  as of an earlier ledger cursor.
- **Existing routes.** The `ledger` verbs call ledger routes that already
  existed, so this work adds no HTTP routes for them.
- **`historicaldata-status`.** This verb reads a local archive path that the
  operator names. Like the securitymaster CLI, it first loads the instance's
  enabled modules from `--state-dir` (default `$TESSERA_STATE_DIR`, then the
  current directory) and refuses with `trading_module_disabled` unless the
  trading module is enabled there. It loads those modules without recording a
  skipped activation: an enabled module that cannot activate gets no
  `research_module.activation_skipped` audit row from this verb (the control
  service still records one when it starts), so the verb writes nothing to the
  state database. It exits with:
  - 0 when every file verifies;
  - 1 on any mismatch;
  - 2 when the trading module is not enabled, or the archive or its manifest is
    missing.

## Private plan references

An experiment that carries a module extension, such as a locked Trading plan, is private. The reads below
show its id and digests to the instance owner only. For this rule the owner is the root owner credential, or a human
session issued from it. Enrolled people, agents and the approver of a
[smoke credential pair](mcp-steering.md#credentials-from-a-smoke-grant-owner-run) are not the owner, and the
person or agent that created the plan gets no exception here.

| Read | What anyone but the owner gets |
| --- | --- |
| Gate scores: `GET /attempt-programs/{id}/scores`, `.../scores/{score_id}`, and the answers of `POST .../scores/compute` and `POST .../scores`, replays included | `binding.plan_digest` and `binding.experiment_id` are null, and `binding.plan_ref_withheld` is `true` |
| Recorded gate computes: `GET /attempt-programs/{id}/score-computes` | `plan_digest` is null, and `plan_ref_withheld` is `true` on the record |
| Holdout claims with a typed `statistic`: `GET /projects/{id}/holdout-claims`, `GET /campaigns/{id}/holdout`, and `holdout_claims` in `GET /campaigns/{id}` | In `statistic`, `experiment_id`, `plan_digest` and, if present, `gate_card_digest` are null, and `plan_ref_withheld` is `true` |
| A receipt that holds such a claim: `GET /campaigns/{id}/receipt` | The same in each such claim. The plan's id and digests are also removed from the rest of the receipt body, and so are those of every private plan in `experiments`, whichever version it names. The body carries `plan_ref_withheld: true` itself |
| Proposed plan versions in the inbox: `GET /inbox`, `GET /projects/{project_id}/inbox` | The item is missing, see [Owner inbox](owner-inbox.md#proposed-private-plans) |

- **The MCP tools and CLI verbs** that call these routes return the same reduced records.
- **The mark is absent when nothing was withheld.** The other fields, such as the result, metric, value and verdict, stay.
- **Longer text** in those claims and receipts that contains the plan's id or digests has `[withheld]` in their place.
  So do refusals of the two score `POST` routes that contain the plan's id or the digest of one of its versions.
- **If the server cannot establish that the caller is the owner**, for example because the lookup fails, it
  withholds, even from the owner. For anyone else, a plan that is missing or cannot be read counts as private.
- **Experiments without a module extension** are shown as before.
- **Stored records do not change**, and neither do `result_digest` and `receipt_digest`. They cover the stored
  record, so they cannot be recomputed from a reduced one. The receipt reader reports such a receipt as
  [redacted and not verified](campaigns.md#receipt-contract-and-reader).

**What this does not cover.** It is not a rule for every record that names a plan. Among others, a campaign's
`spec.experiments`, the `experiments` section of a receipt without such a claim, attempt programs and their
attempts, and the approval delegation and escalation views (`GET /approval-delegations/{delegation_id}`, its
`/decisions`, and `GET /projects/{project_id}/delegation-escalations`) can still name it to people and agents who may
read them. The Trading module's config and the proposals to change it have their own rule, see
[owner-only module config](trading-api-and-mcp.md#owner-only-module-config).

## Numbering

This work adds no schema migration and no decision record. It does not claim
any migration or ADR number.
