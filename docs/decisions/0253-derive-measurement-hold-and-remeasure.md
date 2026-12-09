# ADR 0253: A failed derive after a retained metrics file is held or re-measured, not a permanent miss

## Status

Accepted. Amends ADR 0237 (post-verification bookkeeping holds) and ADR 0239 (a stage
succeeds only if it produced its declared metrics). Schema 95 (an additive, append-only
receipt-revision table). Weakens no fail-closed budget, authority, or sealed-scope rule.

## Context

ADR 0239 fails a clean exit as permanent `metrics_incomplete` when a required metric is
not recorded. ADR 0237 already holds other post-verification bookkeeping (`resolve_attempt`,
`link_artifacts`, grant reconcile, lineage, disposition and custody release) on `Conflict`
or `StoreError`, but `derive_measurement` was not on that list. The runner caught a refused
derive, stored the measurement as not recorded, and ADR 0239 then failed the stage, even
when the metrics file was already in the retained manifest.

A live verified run showed this gap: the job wrote a complete metrics file into custody,
then every derive step failed (most likely a revision or lock conflict in the settle
window). The required fields were present in the file as numbers; the official attempt
still had null values and the campaign ended `failed`. Replay-bookkeeping is refused on a
finished campaign, so that door could not recover it. Treating this as a scientific miss
would throw away a valid run and spend again to redo finished work.

A derive can also fail because the file is present but the pointer has no unambiguous
finite number. That case is a real “not recorded” and must still be `metrics_incomplete`.

## Decision

1. **Hold a retryable derive.** `derive_measurement` is a post-verification bookkeeping
   step when the metric's artifact is already in the retained manifest. A revision or lock
   `Conflict`, a `StoreError`, or a `Forbidden` that ADR 0237 already holds, is retried
   with the same rebuild and bounded backoff (a first `Conflict` is rebuilt at once; five
   automatic tries; then `campaign.bookkeeping_needs_operator`). The attempt keeps its
   status, the stage stays `running`, and the runner does not conclude `metrics_incomplete`.
   The existing “no unambiguous finite numeric value at pointer” `Conflict` is not held:
   it stays not-recorded and may still fail the stage under ADR 0239. A missing file in
   the manifest is unchanged (not recorded). Every derive failure is journaled with the
   exception class and message; no SQL, parameters, row data, or secrets.

   Every holdable derive `Conflict` is held, not only a revision or lock conflict: that
   includes a custody-integrity refusal (“Output custody integrity check failed.”). Such a
   refusal does not become `metrics_incomplete`; after the bounded tries it ends in
   `campaign.bookkeeping_needs_operator`, so a person looks at possibly corrupt custody
   instead of the runner calling it a scientific miss. The failure log is at `warning`.

2. **Owner re-measure.** The owner (never an agent or worker) may re-derive a settled
   `metrics_incomplete` attempt from its already-stored metrics artifact:
   `POST /campaigns/{id}/re-measure` with `{stage_key, attempt, reason, artifact_sha256}`
   or `tessera campaign re-measure`. The derivation is `experiments.retained_json_number`,
   the one `derive_output_measurement` uses, so “value missing” means the same in both.
   It applies only when the campaign failed by exactly this miss:
   - the campaign is `failed` with stop reason `stage_failed:<stage>:metrics_incomplete…`;
   - the attempt is the stage's latest, and the stage is `failed` with no stage cancel;
   - every other stage is `succeeded`, or `skipped` with no attempt and no stage cancel
     because it reads this stage's outputs, directly or transitively.

   The corrected stage gets its stop-rule results and its output index rows
   (`campaign_stage_io`) in the same transaction, as a normal success writes them, so a
   revived stage can bind the corrected stage's outputs. If a `stop_when` or resource-limit
   rule fires on the corrected values, nothing is corrected (`stop_rule_fired`), since the
   outcome would not be a plain success. Those dependants (and only those) return to
   `pending`. The campaign's new status uses
   `_maybe_complete`'s rule with the stop reason cleared: `running` with steering paused
   when a stage was revived (nothing spends until the owner resumes), otherwise
   `succeeded`. Spend, holds and grants are unchanged. A new append-only receipt revision
   (schema 95) supersedes the original receipt; the original row is never updated or
   deleted, and `load_verified_receipt` returns the latest verified revision. When the
   campaign is reopened as `running`, its later terminal transition in `_finish` appends
   one more revision (the original receipt key already exists) and emits
   `campaign.completed` as usual, so readers see the final outcome.

   Audit: `campaign.remeasure_requested` before the derive, then `campaign.remeasured`
   with the attempt, stage and campaign status change, the revived stages and the receipt
   revision (also when the field is still missing and nothing is corrected). A correction
   that ends the campaign emits `campaign.completed` like `_finish`. The same idempotency
   key replays the recorded response; a new key after a correction with the same hash at
   the metric's path is a no-write `already_corrected`. If the fields are still genuinely
   missing, the attempt stays `metrics_incomplete` and the campaign is unchanged.

   Snapshot releases: `_finish` freed the campaign's releases when it first ended. A revived
   stage has no attempt yet, so its first attempt takes a fresh release through the normal
   placement path (as after a steering pause, ADR 0167); nothing reuses a freed release.
   The release expiry is still capped by the campaign approval, so an expired approval
   refuses the revived stage the usual way. A campaign that runs in `continue` mode names
   its first *still failed* stage when it ends, not the corrected one.

3. **Refusals (409, nothing written).** The artifact hash does not match the stored
   bytes or the manifest; a compute lease on the attempt or campaign is still held; the
   stage, or a stage it would revive, has an evaluation/holdout scope or any seal role
   (`stage.roles` non-empty: under ADR 0164 that is the only way a stage reads sealed
   data); the attempt is not the latest settled `metrics_incomplete`; the campaign is
   `cancelled`, `stopped` or failed for another reason; another stage failed, was cancelled
   or blocked; a stage was skipped for another cause (including a fail-fast skip of a stage
   that does not read this one). A refused correction writes nothing.

## Consequences

- A lock in the settle window no longer turns a retained metrics file into a permanent
  scientific failure. A truly missing or unreadable field still does.
- A finished campaign that already has the file can be corrected without a resubmit.
  Receipt readers must go through `load_verified_receipt` (now revision-aware).
- If another change owns schema 95 at merge, raise `RECEIPT_REVISIONS_SCHEMA_VERSION`,
  `LATEST_SCHEMA_VERSION`, and the fresh-database insert together.

## Not done here

Recovering a fail-fast campaign whose independent sibling stages were skipped by the stop
(refused; resubmit instead); recording lineage for a previously failed attempt (ADR 0239
skipped it); other unindexed
event-log lookups; deploying this change; automatically resuming a paused campaign after
re-measure.
