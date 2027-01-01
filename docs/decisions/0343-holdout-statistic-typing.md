# ADR 0343: Holdout statistic typing and per-opening limits

## Status

Implemented (schema 101: one nullable column). Extends
[ADR 0068](0068-sealed-holdout-evaluation-stages.md) sections 1, 6, 7 and 8.

## Context

A holdout stage on a plan-sealed snapshot may not carry `gate_evidence`, so its returns are
never a plan-bound gate score. Before this decision a claim closed with whatever stage
`metrics` the spec declared, the plan did not say which number was the holdout statistic, one
opening could report any number of metrics (one per model, for example), and the holdout
stage's output could still be scored as a diagnostic, any number of times.

## Decision

1. **Plan field (extends 0068 section 8).** A module plan may declare
   `sealed_holdout.statistic: {metric, report, model_inputs}`. It is optional and requires
   `claim_scope`; an unscored plan already excludes `claim_scope`, so it excludes `statistic`.
   `metric` is one metric name, the holdout statistic. `report` lists 0 to 8 further metric
   names the stage may record. `model_inputs` names 1 to 8 stage inputs; its length is the
   plan's limit on models per opening. Names in each list are distinct and `metric` is not in
   `report`. The field is left out of the dump when unset (and `report` when empty), so a plan
   without it keeps its digest. It reaches core through the existing `split_policy` hook as
   `holdout.statistic`, emitted only when set; `declared_split_policy` returns it as
   `holdout_statistic` (`None` when unset). A malformed value fails closed.
2. **Per-opening checks (extends 0068 section 8).** When the current locked plan declares
   `statistic`, `plan_claim_problem` also requires, after the claim-scope check:
   - `holdout_statistic_not_planned`: the stage's `metrics` names are exactly
     `{metric} ∪ report`, and every one of them is required for the stage to succeed
     (`required_metric_names`; a planned metric declared `required: false` is refused), so
     every number the plan types is recorded and finite when the stage succeeds;
   - `holdout_inputs_not_planned`: the stage's inputs are exactly the holdout input, the
     `model_inputs` names, and inputs whose every content digest is a value of the plan's
     pinned inputs (the `gate_pinned_inputs` hook). There is no other allow-list: the pinned
     inputs already are the plan's list for configuration files and code bundles. The holdout
     input is never a model input. Each model input resolves to exactly one content digest: a
     stage input reading one output path, or a snapshot or artifact with one file. A model
     input holding several files (several paths, an artifact folder) is refused, so the
     length of `model_inputs` is a real limit on models per opening and the typed record
     names each scored model by one digest.
   These run wherever the plan check runs: submit and approval (409 with `code`), before input
   release (the attempt fails with `sealed_partition` and the reason starts with the code), and
   inside the claim transaction. If the plan's statistic, plan reference or pinned inputs cannot
   be read, no claim is authorised (`holdout_claim_not_planned`).
3. **Typed record (extends 0068 sections 6 and 7).** `campaign_holdout_claims.statistic_json`
   is written when the claim opens, in the claim transaction right after the plan check, from
   the plan that authorised it: `{metric, value: null, experiment_id, plan_digest,
   model_inputs: [{name, digest}]}`. A model input's `digest` is its one content digest (a
   one-file snapshot or artifact; for a stage input reading one output path, the sha256 the
   upstream stage's succeeded attempt recorded, or `null` only if that record names none).
   `score_claim` fills `value` from the attempt's measurements in the same `UPDATE` that
   closes the claim, so it reads no plan, and a later re-lock cannot retype a past opening.
   **A scored typed claim always carries a finite `value`.** Section 2 already requires the
   statistic's metric; as a backstop, `score_claim` passes the value through the finite-number
   test of `campaign_metric_verification` (no null, NaN, infinity, string or boolean). A value
   that fails it closes the claim `spent` with `close_reason = 'statistic_not_finite'` and no
   scored values, as a claim whose stage did not succeed is spent: the partition stays claimed
   and the stage's outcome is not rewritten (raising would roll back the stage's success and
   leave the runner retrying the same transaction). A spent claim keeps `value: null`. Claim reads return it as `statistic` only when the column is
   set, so it appears on `GET /campaigns/{campaign_id}/holdout`,
   `GET /projects/{project_id}/holdout-claims`, the receipt's `holdout_claims` section, the MCP
   tools `tessera_campaign_holdout` and `tessera_campaign_holdout_claims`, and the CLI
   `tessera ledger campaign-holdout` and `tessera ledger holdout-claims`, while claims under a
   plan without `statistic`, and the receipts that carry them, keep their exact bytes.
   Amended 2027-01-01: these reads show a private plan's `experiment_id` and digests to the
   instance owner only ([private plan references](../trading-read-surfaces.md#private-plan-references)). The stored claim and receipt are unchanged.
4. **No re-scoring of holdout output (extends 0068 section 1).** `_compute_score` refuses, for
   compute (`POST /attempt-programs/{program_id}/scores/compute`) and record
   (`POST /attempt-programs/{program_id}/scores`) and for any role (gate or diagnostic),
   returns whose periods digest is recorded as an output of a stage that declares
   `evaluation.holdout` on a **plan-sealed** partition (sealed by any locked plan version, as
   `plan_seals` defines it), whether or not the plan declares `statistic`:
   `score_source_is_holdout`, HTTP 409. The lookup searches every campaign of the program's
   organisation (`campaign_stage_io`), so a diagnostic with no `campaign_id` is covered too.
   Unreadable plan seals refuse when the digest is an output of any holdout stage, and a
   matching campaign whose stored spec no longer parses refuses (whether its stage is a
   holdout is unknown; fail closed, as the unreadable plan seals). The reason names the
   matching campaign and stage only when that campaign is the request's `campaign_id`;
   any other is "another campaign (not described)", since the lookup is organisation-wide.
   - It is a ledger-honesty rule, not secrecy: the output remains a readable artifact.
   - There is no flag. A rule that can be switched off is not a rule the ledger can cite.
   - A holdout on a partition no plan seals is not refused: such a stage may carry
     `gate_evidence` today, and refusing it would refuse scores admitted under the current
     contract.
   - Stored scores are untouched: nothing is migrated, flagged or hidden.
   - Limit: the check matches the periods digest; re-encoded periods defeat it.
   - This is the one behaviour change for existing plans: a caller that today records a
     diagnostic over a plan-sealed holdout stage's output is refused. Before upgrading, count
     such stored diagnostics to size the change.

## Schema

Schema 101 adds `statistic_json TEXT` as the last column of `campaign_holdout_claims` (fresh
`CREATE TABLE`) and by `ALTER TABLE ... ADD COLUMN` in the 100 → 101 migration (idempotent).
No backfill: a closed claim cannot change, and older claims have no typed statistic. The
existing triggers already forbid changing a closed claim.

## Rollback

Once a plan carrying `sealed_holdout.statistic` is locked, do not roll the Trading module back
past the release that introduced the field: the older module's plan model refuses it, so
`plan_seals` cannot read that locked version and fails closed (`plan_seal_unreadable`) for the
whole instance. A control plane rolled back past schema 101 refuses the newer database.

## Consequences

- Access classes are unchanged: agents read claims, only an approved spec opens one, and
  nothing in MCP opens a claim. No route was added.
- The platform does not check what the scorer computes, and the statistic carries no
  direction or threshold: it is a typed number, and the verdict stays the owner's.
- End-to-end use under the Trading module still needs the holdout stage admitted under a strict
  split policy (the "Limit today" in `docs/trading-module-v1.md`); until then the checks are
  exercised with a synthetic module.
