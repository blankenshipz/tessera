# 0237 — A verified run whose later bookkeeping step is refused is held, not failed

## Status

Accepted. Narrows ADR 0038 (delegated steps) and ADR 0210 (forward-step failures) for the steps
after verification. No schema change and no migration.

## Context

After a run is verified (its provider's observation is `succeeded`: a passed worker exit, or a
Salad run with `salad_verdict='ok'`), the runner still makes several delegated calls that only
record what already happened: the disposition and custody release of the output manifest,
`resolve_attempt`, `link_artifacts`, the grant's `reconcile_grant`, and the lineage nodes and
edges. Any of them could return `Conflict` (a revision moved by another writer, a new guard),
`Forbidden` or a `StoreError`. `StepExecutor.run` then marked the intent `failed` (sticky) and
`_attempt_failed` made the attempt `failed_permanent` / `step_refused`: the stage failed and the
campaign stopped, although the run was valid and, if the refusal came in lineage, already
settled. Nothing had a clock or an exit except a person's recovery tool.

## Decision

1. **Scope.** The held behaviour applies only to the steps above (`POST_VERIFICATION_STEPS`), on
   the runner's forward path (`exited` → `succeeded`), and only when the attempt is verified at
   the time of the refusal: its status is `exited`, `collected`, `resolved`, `measured` or
   `reconciled`, its provider's observation is `succeeded`, and its operation was not cancelled
   by anyone but the live check's own stop of a verified pass (the resolution store's own rule,
   ADR 0075 amendment). Only a definite answer counts: a temporary fault while reading it (a
   locked or busy database, a timeout, a brief I/O error) defers the step as a `StepTransient`
   and a host fault pauses the runner, so neither fails a verified run; any other read error is a
   definite "not verified". Unwind and cancel paths, and every step before verification, are
   unchanged: a refusal still fails the attempt.

   The cancel check differs from the resolution store's rule in one direction: an attempt with no
   `operation_id`, or whose `external_operations` row is missing, counts as "no cancel", so the
   run is treated as verified, while the resolution store refuses a success for a missing
   operation. The effect is a hold where the store would have refused, never a failure or a
   settlement, so it is safe for money; the refusal stays visible as a held step with its clock
   and operator exits.
2. **Held, not failed.** A refusal (`Conflict`, `StoreError`, or a `Forbidden` while the approver
   is live, the authority current and the campaign forward-legal) leaves the intent `pending`
   with `held:<tries>:<class>` in its `error_class`. The attempt keeps its status, so the stage
   stays `running` and the other stages advance; the outputs stay where they are; the hold and
   settlement are untouched (the hold itself frees and settles nothing). `StepHeld` is a
   `StepTransient`, so one that escapes a stage is a deferral, never a counted error. A
   `Forbidden` because the delegation lapsed keeps the `DelegationLapsed` pause.
3. **Rebuild once.** A first `Conflict` is rebuilt at once: the refused intent committed nothing
   (an intent completes in its effect's transaction), so it is marked `abandoned` and the request
   is rebuilt from fresh state (a fresh `expected_revision`) in a fresh slot (`ordinal +
   1_000_000 × n`, which keeps `ordinal % 1000`), and called once more. Only a second refusal is
   held. On every later replay, a held intent whose rebuilt request differs is abandoned the same
   way and the held count carried to the new slot. If that held intent is no longer pending when
   the rebuild looks (a runner that lost its lease completed or abandoned it meanwhile), the step
   is deferred as a `StepTransient`, never failed, and the next pass picks up the completed
   intent (or continues past the abandoned one).
4. **Clock.** Held replays back off (30 s doubling to 600 s, in memory as for transient replays;
   the count is persisted) for `HELD_REPLAY_LIMIT` = 5 tries. Each try records one
   `campaign.bookkeeping_held` event. At the bound the runner stops calling the store, records
   one `campaign.bookkeeping_needs_operator` event with `needs operator: bookkeeping <step>
   refused <class>`, and the stuck detector reports one `no_progress` finding per held step at
   once (the findings code check is fixed, so the code is reused, marked `bookkeeping_held` in
   evidence, with suggested action `replay_bookkeeping_step_or_cancel_stage`).
5. **Exits.**
   - *Replay:* the owner's control credential (never an agent or worker) asks for one more try:
     `POST /campaigns/{id}/replay-bookkeeping` with `{stage_key, attempt, reason}` or `tessera
     campaign replay-bookkeeping`. One audited `campaign.bookkeeping_replay_requested` event is
     written per held step past the bound, bound to its held count, in the request's own
     transaction with its idempotency record. It grants nothing (the step is one the approval
     already delegated), settles and frees nothing. The runner makes one rebuilt call; another
     refusal is held at the next count and needs another request. Refused (409, nothing written)
     for a finished campaign or while the runner is still replaying automatically.
   - *Abandon (reduce-only):* the existing stage cancel (`POST /campaigns/{id}/stages/{key}/cancel`)
     or campaign cancel. It unwinds the grant through its provider as for any active attempt and
     ends the attempt `cancelled`; the retained artifacts stay in custody and are not deleted.
     They are not written as the stage's outputs.

## Limits

- Only `Conflict`, `Forbidden` and `StoreError` are held. A deterministic exception of another
  type from a forward post-verification step still fails the attempt (ADR 0210); a reduce-only
  step's still replays and counts toward the breaker.
- The backoff is per process; a restart replays a held step at once (the count is kept).
- The abandon exit does not register the outputs; a re-run reuses only succeeded outputs.
- A dedicated stuck code would need a migration that widens the findings check.
- The held count is per approval: a re-approval abandons the pending held intent and starts the
  slot from zero tries, which buys one more immediate rebuild and another 5 automatic replays.
  An owner's replay request is matched by campaign, stage, attempt, step, slot and held count,
  not by approval id, so a request made under an earlier approval can match a new held intent at
  the same count and give it one replay nobody asked for under the new approval. Both are bounded
  (each replay is one call of a step the approval already delegated) and grant, free and settle
  nothing, so neither can spend money.

## Amendment: a lineage edge that would close a cycle is skipped

A cycle in the append-only lineage graph never clears, so holding such an edge could only end in
"needs operator" with every dependent stage waiting. The runner now checks each edge first and
leaves a cyclic one out, recording one `campaign.lineage_cycle_skipped` event; a refusal whose
edge has become cyclic in the meantime is treated the same way, and the slot's pending intent is
abandoned with the event. Stages already held on a cycle complete on the next pass. Every other
lineage refusal is held as above, and the human lineage API still refuses a cyclic edge.
