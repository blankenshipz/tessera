# 0234 — One stage's failure or unknown outcome holds only its dependants

## Status

Accepted. Amends ADR 0038 (the fail-fast stop, an unknown outcome blocking the campaign, an
unknown exposure refusing a reservation) and ADR 0216 (`blocked` as the unknown state). No
migration. A new optional spec field; an absent field changes no digest.

## Context

One stage's failure set the campaign stop reason `stage_failed:<key>:<reason>`, skipped every
pending stage and ended its siblings' scientific retries. One unknown attempt blocked the whole
campaign, and `blocked` has no clock of its own. A reservation made while any unknown attempt
existed inserted a terminal `refused_budget` attempt (failure class `exposure_unknown`) and the
stop reason `budget_refused:<key>`. For a wide fan-out of independent stages, one infrastructure
exhaustion forced a rerun of the whole campaign.

## Decision

1. **Spec field.** `on_stage_failure: continue | stop`, at campaign level on v2 specs and per
   stage. The failing stage's own value governs; a stage without one takes the campaign's. A v2
   spec without the field means `continue`. A v1 spec (its shape is frozen) keeps `stop`. An
   absent field is omitted from the canonical spec, so existing digests are unchanged. An unknown
   value is refused with 400 at submit. The value is part of the approved spec recorded on the
   campaign.
2. **A failure under `continue`.** The campaign gets no stop reason. One `campaign.stage_failed`
   event records `{stage_key, reason, on_stage_failure, dependants}`. The stage's transitive
   dependants are `skipped` by their dead input; a stage never runs on a missing input.
   Independent stages reserve and run under the same caps as before (campaign cap, route width,
   concurrency, provider exposure gates). Siblings keep their scientific retries. The campaign
   ends `failed` (no new status) when no stage can still run; the stage statuses on the receipt
   show the split, for example 2 of 3 succeeded. Its terminal reason is the first stage failure,
   `stage_failed:<key>:<reason>`, as the fail-fast stop would have named it. `stop` keeps the ADR 0038 fail-fast stop exactly.
3. **An unknown outcome under `continue`.** The stage is `blocked_unknown` and one
   `campaign.stage_held_unknown` event is recorded. Its dependants stay `pending`; a stage never
   runs on an unproven input. The campaign stays `running` while another stage can still make
   progress. The running pass applies the same evidence exits to the held stage as a blocked
   campaign does: the not-started auto-reconcile and a person's reconcile of the grant. A running
   campaign does not free its other stages' input releases on that path. When nothing else can
   progress (every remaining stage is held, depends on a held stage, or waits on an unknown for
   its reservation), the campaign blocks as before. One `campaign.blocked` event then carries
   `needs_operator` (`needs_operator:unknown_holds_rest:<key>`), `held_stages` and
   `bound_seconds` (1800). The stuck detector already reports `attempt_outcome_unknown`
   immediately and `campaign_blocked` for a blocked campaign. Once such a block is older than
   its `bound_seconds`, the detector also reports `blocked_past_bound` (evidence: the
   needs-operator reason, the holding stage, the bound and the blocked age; suggested action
   `reconcile_the_named_unknown_attempt_or_cancel_the_campaign`; stage cancel does not apply to a held stage or a blocked campaign). That is the
   block's clock. Under `stop`, an unknown blocks the campaign
   immediately, as before.
4. **Reservation waits.** A reservation made while an unknown outcome could matter waits. No
   attempt is created and nothing is terminal. One `campaign.reservation_waiting` event records
   `{stage_key, attempt, reason}` with `reason` one of `unknown_attempt`, `unknown_attempt_cap`,
   `exposure_unknown`. The cases are:
   - an unknown attempt that is not yet held alone with its hold intact (`unknown_attempt`);
   - unknown experiment exposure (`exposure_unknown`);
   - any unknown attempt when the cap would be over, since its settlement may free room
     (`unknown_attempt_cap`).

   A stage held alone under `continue` (`blocked_unknown`, attempt unsettled) does not hold
   independent reservations, because its hold stays inside `held_cents`. `refused_budget` stays
   only for a real overrun with every outcome known. A stage whose positive hold waits on the
   provider exposure gate counts as waiting for the block rule in decision 3. A reservation
   waiting on unknown experiment exposure while no stage is held keeps the campaign `running`
   with no needs-operator reason and no bound; only the stuck detector's `no_progress` finding
   surfaces it, after an hour.

   A held stage's unknown attempt may still be running on its provider, so it counts as a busy
   stage toward `max_concurrent_stages` until it settles.
5. **Execution safety.** An attempt whose own status is `unknown` is never leased or launched
   while its campaign runs. The Salad work list reports such an item with `campaign_status`
   `blocked` (keepalive and observation only) and omits one that is `awaiting_lease`. The lease
   route and the pending-grant list refuse a grant whose attempt is unknown.

## Interaction with ADR 0233

The reconciled-unknown sweep must not settle a `blocked_unknown` stage of a running campaign
that the runner drives (decision 3). Whichever of the two changes merges second makes the sweep
skip runner-driven held stages.

## Money

Unchanged. The campaign cap bounds everything. An unknown attempt keeps its hold, and nothing is
settled or freed without proof. The Salad exposure gates are unchanged: an unknown Salad attempt
with open exposure still holds every positive Salad hold in the campaign. Isolation then helps
stages on other providers and stages whose holds are zero.

## Not changed

These still block the whole campaign: the Salad charge-overdue block (ADR 0216 section 2), the
estimated-overrun and late-charge `budget_overrun` blocks, the settlement-mismatch block, the
stored-spec block and the runner-error breaker. Their exits run on the blocked pass, or they are
money-integrity stops. Campaigns already running keep their stored spec. A v2 spec without the
field now continues.

## Consequences

- Cancelling the failing stage is no longer needed to let independent stages run.
- A campaign with a failed stage under `continue` ends `failed` after its independent stages
  finish, not at the first failure. Pass `on_stage_failure: stop` to keep the early stop.
- An operator who sees `needs_operator:unknown_holds_rest:<key>` reconciles that stage's unknown
  attempt, or cancels the campaign.
- ADR 0233's reconciled-unknown sweep treats a `running` or `stopping` campaign's
  `blocked_unknown` stage as owned by that campaign's pass (`_drive_held_unknowns`): it never
  settles that attempt in the pass's place or names it after its 4 h bound, so a held stage's
  reconcile always goes through the retry, fallback and isolated stage failure above.
