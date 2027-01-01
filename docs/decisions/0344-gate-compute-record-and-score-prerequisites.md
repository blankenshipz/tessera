# ADR 0344: Gate-compute record and planned score prerequisites

## Status

Accepted. Extends the attempt ledger, ADR 0341. Schema 102: one additive table (numbered 101
while in development and renumbered to follow holdout statistic typing's schema 101, ADR
0343). Part B adds no schema.

## Context

`POST /attempt-programs/{program_id}/scores/compute` returned the full gate result and wrote
nothing. `plan_ordinal` counts only stored gate scores, so a caller could look at the gate
number any number of times and then store one score that reads `plan_ordinal: 1`. Nothing
required the planned diagnostic battery to be stored before the gate number was seen.

## Decision

### Part A: every gate compute is recorded

- **Table.** `research_attempt_score_computes` has the columns `id` (`rcompute_*`), `org_id`,
  `program_id`, `campaign_id`, `plan_digest`, `input_digest`, `result_digest` (null when
  refused), `outcome` (`computed` or `refused`), `refusal_code` (null when computed),
  `n_trials`, `plan_compute_ordinal` (null when refused), `created_at`, `created_by` and
  `created_credential_id`. It has indexes on `(plan_digest, id)` (counting) and `(program_id)` (the
  per-program list read) and no-update and no-delete
  triggers, like `research_attempt_program_scores`. It is created by
  `create_attempt_ledger_schema` and by the schema-102 migration, so fresh and upgraded
  databases converge. The table never holds the result or the periods.
- **Route class.** The compute route stays class `read`, behind `_require_reader`, with no
  idempotency key. Who may look at a gate result is an authority question, and this ADR
  changes the record, not the authority. Moving the route to `propose` would silently take a
  permission away from read-only agents.
- **What `mutates: false` means.** In both manifests, `mutates: false` on this route means it
  "changes no research state": no score, no ledger entry, no spent slice and no change to N.
  The route is **not retry-neutral**. Every gate compute appends one row, so a retry is a
  second look. Both manifests' `side_effects` say so: "a gate compute appends one compute
  record; a retry is a second look". The module manifest takes it from the route's
  `SIDE_EFFECTS` entry; the platform manifest, which the agent host loads, takes it from the
  registry builder's `MCP_SIDE_EFFECTS` override for `tessera_attempt_score_compute`. The
  platform entry's `idempotent: true` is derived from the route class (a `read` route without
  an idempotency key) and does not mean retry-neutral; `side_effects` is the disclosure. The
  MCP tool's annotations agree with it: `readOnlyHint=false` and `idempotentHint=false`, although
  the route class is `read`.
- **Write transaction.** A gate compute runs in its own `BEGIN IMMEDIATE` transaction. It
  applies the smoke-credential route check and the `control_recovery` restore hold, as
  `_mutate` does. Over HTTP a smoke approver is already refused on this POST, gate or
  diagnostic, by the API's credential route check; the store's own check keeps a gate compute
  refused (and unrecorded) for any caller that reaches the store directly. During a hold a gate compute is refused (403), because it cannot be
  recorded. A diagnostic compute writes nothing, takes no write lock, and answers null for
  `compute_id` and `plan_compute_ordinal`.
- **Refused computes.** `_compute_score` exposes the plan digest as soon as
  `plan_scoring_terms` returns. A refusal after that point is recorded with `outcome: refused`
  and the code: any 409 (`AttemptLedgerRefused`, including the Part B codes) and any 400
  `StoreError`, such as `score_input_invalid` from the harness. The computation runs
  under a savepoint; on a recordable refusal the wrapper rolls back to it, inserts the row,
  commits the row in the compute's write transaction, then re-raises the original refusal. The
  savepoint guarantees nothing else the refused computation might have written is committed. The row's `input_digest` is the digest of the submitted
  request, since a refusal may come before the terms resolve. A refusal before the plan
  resolves records nothing and reveals nothing: 401, 403, 404, no campaign, an unverified
  receipt, a campaign outside the program, or an unreadable plan. Refused rows never count in
  `plan_compute_ordinal` or `plan_computes_before`.
- **Counting.** `plan_compute_ordinal` is the row's position among computed (non-refused)
  gate computes under its plan digest, in any program, as `plan_ordinal` counts scores. A
  per-program count would reset when a new program is opened. It is counted inside the insert
  transaction.
- **`plan_computes_before`.** On a stored gate score, this is the number of computed gate
  computes under its plan digest that were recorded before it. Row ids from the two tables do
  not compare, so the count is not derived at read time. It is counted inside the score's own
  write transaction and stored beside the result, outside `result_digest`, as `plan_ordinal`
  is. A score recorded after N computes therefore always reports N, however many computes
  follow. A score stored before this ADR reads null: earlier computes were never recorded.
- **Not in the digest.** `compute_id`, `plan_compute_ordinal` and `plan_computes_before` sit
  outside `_DIGESTED`. `result_digest`, `plan_ordinal` and `n_trials` are unchanged by Part A.
- **The record route recomputes.** The recompute inside `propose_score` is not a compute row;
  it is the score. A refused `propose_score` records nothing, because its transaction rolls
  back and state, event and idempotency stay in one transaction.
- **Read.** `GET /attempt-programs/{program_id}/score-computes` is class `read` and returns
  `ScoreComputeRecordListOut`. It is pinned by `cursor` like `list_scores`, oldest first,
  filtered by program, and shows each row's global ordinal. Its `note` says that computes
  before schema 102 were never recorded. The MCP tool `tessera_attempt_score_computes_list`
  (`experiments:read`, `loop_callable: false`) and the CLI verb `tessera ledger
  score-computes <program_id>` read the same route. Amended 2027-01-01: a private plan's
  `plan_digest` is null for everyone but the instance owner
  ([private plan references](../trading-read-surfaces.md#private-plan-references)). The stored row is unchanged.
- **Cursor churn.** The table is inside the ledger cursor domain (`research_attempt_*`). Every
  gate compute, by anyone, moves the ledger cursor, so pinned ledger reads answer
  `cursor_moved` more often. That is accepted, because the list must be pinned too. A gate
  compute also holds the control plane's write lock while it scores (as `propose_score`
  does), and the route is open to read-only agents with no rate limit, so a reader computing
  in a loop delays other writers and keeps the cursor moving; lock contention on this route
  can now answer a busy error where it could not block before.

### Part B: planned prerequisites (opt-in)

- **Plan field.** `scoring.prerequisites` is optional, with at most 8 entries of the form
  `{label, stage, output, detects_edge?}`.
  - `label` must be one of the same plan's `scoring.diagnostics` labels, and may appear only
    once.
  - `stage` is a campaign stage key.
  - `output` is an output path that follows the `scoring.gate_output` rules.
  - `detects_edge` is optional and is the only pass condition. `killed` and criterion results
    are gate verdict terms, and reading them would make one gate depend on another gate's
    verdict.

  Without the key, the plan's digest, `plan_scoring_terms` output, bindings and input digests
  do not move. `Scoring` is an `_OmitNone` model, and `TradingExperiment._omit_absent_optionals`
  is untouched. `prerequisites` joins `UNSCORED_EXCLUDES` in core and in Trading. An
  unreadable list fails closed as `scoring_terms_missing`.
- **Source.** When the plan declares prerequisites, a labelled diagnostic's stored
  `result.diagnostic` also records `source_stage` and `source_output`. These are the
  prerequisite's own stage and path when the returns are bound there; otherwise the first
  place they are bound; otherwise null. A prerequisite names a path for the same reason
  `scoring.gate_output` does: without it, any output of the run would satisfy the
  prerequisite, and the caller could choose which one after seeing them.
- **Check.** Before a gate compute or record, `_compute_score` requires each prerequisite to
  have a stored diagnostic of the same campaign and receipt. Its `result.diagnostic` must be
  `{label, planned: true, source_bound: true}` with the prerequisite's `source_stage` and
  `source_output`. The check fails in two ways:
  - `score_prerequisite_missing` (409): no such diagnostic is stored.
  - `score_prerequisite_failed` (409): the latest such diagnostic's `detects_edge` differs
    from the condition.

  Both are recorded as refused computes under Part A.
- **Binding.** The gate binding gains `prerequisites: [{label, score_id, result_digest,
  stage_key, output}]`, but only when the plan declares prerequisites.
- **Isolation.** Core never imports `tessera_trading`. The table and column names are generic.

## Consequences

- No backfill. Earlier computes were never recorded, and the list read says so.
- Readers and proposers may still compute. No principal, the owner included, can skip the
  record.
- Non-goals: hiding the gate result from readers, counting diagnostics, rate limits, and
  reading the pass condition into `killed`.

## Upgrade, mixed versions and rollback

- **Upgrade.** Migrate to schema 102 (additive). Regenerate and redeploy the agent-tool
  manifest, since the agent host's copy must match the control plane's
  (`catalog_digest_mismatch`).
- **Rollback hazard.** A locked plan that carries `scoring.prerequisites` is refused by an
  older module, and `plan_seals` then fails closed for the whole instance. Do not roll the
  module back past this release while such a plan is locked. An older control plane refuses a
  schema-102 database, as it refuses any newer schema. Rolling the control plane back means
  restoring a backup taken before the upgrade, and that loses the compute rows recorded since.
