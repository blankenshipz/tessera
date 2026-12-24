# ADR 0294: Release a Salad slot held by an ended run whose group is gone and whose guardian final is settled

## Status

Accepted. No schema change, no migration, no spec, plan or contract digest change. Extends
[ADR 0216](0216-limbo-states-automatic-exits.md)'s person's retryable reconcile and the
[ADR 0241](0241-salad-slot-ledger.md) slot ledger's read views. Restart of the control service
only.

## Context

Since 2026-11-28 an `unknown` attempt of a cancelled campaign (stage `ft-settransformer-s29-…`)
has held one of three Salad route slots. The guardian reads its frame `absent`; the stored
guardian final is closed but shows accrued cost (a few cents, within the hold), and the provider
reads the container group 404. Every sanctioned path refused:

- `reconcile-unclaimed-attempts`: `create_claimed` (a create was claimed).
- `reconcile-retryable`: the guardian's `absent` verdict sends the attempt down the 0-cent path,
  which correctly refuses `absent_accrual_unproven` because the final shows accrual. The
  hold-bound path that would settle it at the hold was never tried for an absent verdict.

The slot ledger (`campaign limits`) showed only counts, so the operator could not see which run
held the slot or why.

## Decision

1. **Settled-absent path.** In `POST /execution-grants/{id}/reconcile-retryable-salad`, when the
   guardian reads `absent` and the 0-cent path refuses with `absent_accrual_unproven` or
   `create_acknowledged`, the attempt settles at its hold (basis
   `guardian_absent_settled_final_bound`) only when all hold
   (`salad_settled_absent.settled_absent_refusal`):
   - the campaign is terminal (`succeeded`, `stopped`, `failed`, `cancelled`); otherwise the old
     refusal stands unchanged;
   - the stored guardian final passes `guardian_bound_refusal` (closed, no orphan, no pending
     escalation, uncertain allocation only with a reconciled close, estimate rounded up and
     bill within the hold, hold at least 1 cent): the settlement is never below the final;
   - no output was kept or collected (`output_kept`);
   - no Salad frame of the attempt reads `open` in control's latest guardian record (no live
     lease or frame);
   - the provider shows the group absent twice, some time apart: an earlier recorded
     `salad-group-state` read (`salad.provider_group_state_read`, outcome `absent`, which is
     only an exact-name 404 plus a complete project list) at least 300 s old, and a fresh
     `group_state` read made by the reconcile request before its write transaction. Any other
     answer (exists, stopped, unreadable, guardian error, rate limit) refuses.
   The grant is reconciled with the shared accounting at the hold, which frees the slot at once
   (`UNKNOWN_ROUTE_SQL` excludes reconciled grants); the event records the provider read and the
   guardian final's estimate and bill. All other refusals and the stale-final path (ADR 0233
   addendum 2) are unchanged.
2. **Dry run.** The request takes an optional `dry_run` (CLI `--dry-run`): the same checks, a
   200 answer with `would_reconcile`, `refusal`, `settlement_cents` and `settlement_basis`, and
   no change to the grant. It still stores an idempotency row and makes a live provider read,
   so the real call needs a NEW idempotency key (a reused key replays the dry-run result or is
   refused as a conflict).
3. **Held slots in plain words.** `campaign_salad_slots.describe_holders` adds attempt, campaign
   status, `held_since` (attempt creation), `age_seconds` and an `explanation` to each holder.
   `GET /projects/{id}/salad-slots` describes the holders the reader may read;
   `GET /campaigns/{id}/concurrency-limits` adds `in_flight.held_slot_holders` (ids only for
   the campaign's own holders; other campaigns of the project as reason, age and words) and
   `held_slots_other_projects`. An unknown holder's explanation names the
   `salad-group-state` check and the `reconcile-retryable --dry-run` release command.
4. **Charge deadline.** `salad_charge_deadline_seconds` is already configurable (ADR 0284,
   300 to 86400, default 3600). The default is unchanged; 600 is the recommended deploy-time
   setting in the campaign-providers document.

5. **A closed final settles before the charge deadline (plan fix #5 part b).** ADR 0284's early
   settlement settles before the deadline only when the clean-guardian check passes (published
   rate above 0, no budget fence, no unknown rate, no bill). A closed final that fails only that
   check (a frame the guardian fenced at its budget or for an unknown rate, one with no recorded
   estimate, or one with a bill within the hold) waited the whole deadline, then settled at the
   hold on exactly the deadline's evidence (`guardian_bound`).
   `SaladStageDriver._closed_final_bound` now settles it at once, after the ordinary bounded path
   and ADR 0284's early path and before the deadline, only when all hold:
   - no compute charge is recorded;
   - the stored guardian final (the executor's, or control's ADR 0284 refresh) is terminal
     (`stopped` or `reconciled`);
   - control's route record confirms termination (`_termination_confirmed`), which the
     deadline itself does not require;
   - `guardian_bound_refusal` passes without attestation: closed by the guardian (`stopped`, or
     `reconciled` by the safety service's provider-confirmed close), no orphan, no pending
     escalation, uncertain allocation only with that close, estimate rounded up and bill within
     the hold when recorded, hold at least 1 cent. A missing estimate does not refuse, because
     the amount is the hold and not the estimate; an unreadable one does;
   - control's own frame-record read is closed (`guardian_bound`'s throttled read);
   - the bound equals the hold.

   The settlement is the hold (provisional `guardian_bounded_hold`), so never below the final's
   estimate or bill, and a later recorded charge is reconciled as for every bounded hold.
   `campaign.salad_charge_early_settled` is recorded once with `rule` `guardian_closed_final`.
   Money is unchanged: the deadline settles the same amount on the same evidence an hour later.
   An orphan, a pending escalation, an estimate or bill above the hold, an operator-attested
   reconcile, an open or unreadable frame record, or an unconfirmed termination still waits for
   the deadline (or blocks there) exactly as before.
6. **The sweep settles the attempt.** After the settled-absent reconcile the grant is
   `reconciled`, and the runner's unknown-attempt sweep (ADR 0233) settles the attempt in the
   terminal campaign: `failed_permanent` with class `infra_reconciled_retryable`, settled at the
   grant's recorded settlement (the hold, basis `human_reconcile`, since a create was claimed),
   the campaign hold released, one `campaign.reconciled_unknown_settled` and one
   `campaign.slot_freed`. That event's `reconcile_basis` now names
   `guardian_absent_settled_final_bound` (read from control's own reconcile event, at a positive
   settlement) instead of the generic `guardian_bound`.
7. **`create_acknowledged` stays an entry, with the guardian's own close only.** The 0-cent path
   refuses `create_acknowledged` because control's records show a provider resource, so cost
   may have accrued; settling at 0 would under-record. The settled-absent path never settles at
   0: it settles at the hold, which is a bound only while the guardian watched the frame and
   closed it. So for this entry the final must be closed by the guardian itself
   (`guardian_bound_refusal` with `attested=False`); an operator-attested reconcile, which says
   nothing about what the resource accrued, refuses `guardian_frame_not_closed`. With that close,
   the two provider reads at least 300 s apart (an exact-name 404 and a complete project list
   each) show nothing can still run or accrue, the final bounds what accrued while it ran, no
   frame reads open and no output was kept, so the hold bounds the whole cost. The
   `absent_accrual_unproven` entry (no provider resource in control's records) keeps accepting a
   person's attested reconcile, as the rest of this route does.

## Not included

- The periodic stuck scan does not run the settled-absent path; it stays a person's route.
- An unconfirmed route termination, or a guardian whose frame record cannot be read, still
  waits for the charge deadline (600 s recommended).

## Consequences

- An attempt whose guardian closed its frame and whose route ended no longer holds its
  campaign in `awaiting_charge` for the deadline; it settles on the next pass at the same amount.
- The s29 phantom slot can be freed with two commands (a group-state read, then, after 5 minutes,
  the reconcile, dry run first) and no database edit. A run that is not ended, a final that is
  not settled, an open frame or any provider read that is not a clean absence still refuses.
