# ADR 0274: Unchanged consecutive route polls fold into one effect and receipt

## Status

Accepted. No schema change and no migration. Changes what `RemoteExecutionStore.record`
keeps in a route's current state. The event log is never rewritten. Builds on
[ADR 0273](0273-route-idempotency-digest-rows.md).

## Context

A running remote route is polled about every 10 to 30 seconds. Each poll appends an
`observe` effect (`begin`) and its receipt (`record`), about 0.7 KB together, and each of those
two saves writes the whole route state as a new `remote_execution.state` event. The state grows
with the poll count, so the history grows with its square. The comment above
`effect_budget` accepted this until the execution-frame model (ADR 0041) replaces route-state
history. After ADR 0273 removed the copies in the idempotency table, this is the larger part of
the control database's growth. On a synthetic 300-poll proxy route the state events reached
80.7 MB, from 40.8 KB per poll early on to 513 KB per poll at the end, with a final state of
261 KB.

Almost all of those polls repeat the previous answer: the same provider id, allocation, state
and status, with only the observation time different.

## Decision

1. **Fold rule (in `record`, `_collapse_unchanged_poll`).** A new receipt is folded with the
   previous one only when all of these hold:
   - the receipt answers an `observe` effect;
   - the effect before it (`effects[-2]`) is also an `observe`;
   - the newest receipt is that previous observe's own receipt, so it was answered;
   - neither receipt carries evidence;
   - the two receipts are equal in every field except `effect_id`, `observed_at`,
     `request_id` and the fold's own `polls` and `first_observed_at`.

   Cost, status, allocation, provider id, termination, provenance, proxy reason and every
   diagnostic must match exactly. Any difference keeps both entries.
2. **What folding does.** The previous observe effect and its receipt leave the current state.
   The new receipt is appended with `polls` (how many consecutive unchanged polls it stands
   for) and `first_observed_at` (the first poll's time). The state gets
   `effects_collapsed`, the count of folded effects. The newest effect and its receipt are
   always kept, so every "last effect id" check is unchanged. Create, start, stop and delete
   effects are never folded. Neither is an unanswered effect or any receipt whose answer
   changed.
3. **The budget is unchanged in meaning.** `begin` refuses at
   `effects_spent(state) = len(effects) + effects_collapsed >= effect_budget(...)`, so a
   folded observe still uses up one effect.
4. **History is kept.** Each folded effect and receipt is still in the earlier state events,
   which are never rewritten. A retried receipt (ADR 0273) replays from the exact state event
   it saved, so a retry after a fold still gets the same result.
5. **Readers.** A read-only survey of every reader of `effects` and `receipts` in `src/`
   found two that use a receipt's time as the start of something: `_started` and
   `_reallocated_at` in `campaign_allocation_instability.py`. Both now use
   `first_observed_at` when it is present. The others read the last effect or receipt, test
   whether any entry exists, or match by the current effect id, and are unaffected. That
   includes the claim and record checks, termination confirmation, the running latch, the
   precreate and unclaimed proofs, provider-evidence existence, live-instance listing and
   control evidence. No model validates stored route state, so the new keys are accepted.
   Stored receipts must never be passed back into `ProviderReadback`, which forbids extra
   keys.

## Consequences

- The synthetic 300-poll route's state events drop from 80.7 MB to 5.3 MB: flat at about
  17.4 KB per poll (two saves of an 8.6 KB state) instead of rising to 513 KB per poll.
- History now grows with the square of the number of *changed* answers only. A route whose
  provider answer changes on every poll, for example evidence hashes of changing logs or an
  IPv4/IPv6 flip in `proxy_address_family`, still grows as before. This rule is conservative
  on purpose; widening the volatile set needs its own review.
- The `campaign_salad._evidence` digest over provider receipts is now computed over fewer
  receipts with extra keys. It is computed once from the latest state, never compared with an
  older digest, so nothing refuses on it.
- Rows written before this change are not rewritten.

## Verification

- `tests/test_route_poll_collapse.py` checks that:
  - unchanged observes fold into one entry with `polls` and `first_observed_at`;
  - a changed answer starts a new entry, and create and start are never folded;
  - earlier events still hold every folded poll;
  - unanswered effects and evidence block the fold;
  - the effect budget counts folded observes;
  - a retried receipt after a fold replays;
  - the instability times use the first folded poll;
  - a 300-poll route keeps its state-event bytes per poll flat.
- `test_remote_execution_routing` now checks `effects_spent` at the budget.
- The ADR 0273 test no longer assumes a growing state.
