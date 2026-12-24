# ADR 0295: `tessera status`, one read-only plain-words view; stuck findings shown, not acted on

## Status

Accepted. Narrows plan item 6 of the 2026-12-12 workflow-usability review and item 7. The view
itself is client-side only. The addendum below adds an optional acting step for the stuck scan. It
runs inside the control service, is off by default, and adds a `tessera serve` option, one event
type, one additive response field and two additive event fields. It needs no schema change,
migration or digest change. The addendum amends
[ADR 0216](0216-limbo-states-automatic-exits.md); see "Amends ADR 0216" below.

## Context

To know the state of a round an operator read `campaign get` per campaign, `campaign limits`, the
slot ledger, the stuck findings and `/operator/health`, plus hand-kept notes. A watcher printed the
same wait line for an hour. On 2026-12-12 one of three Salad slots had been held since 2026-11-28
by an `unknown_unreconciled` attempt of a cancelled campaign; nothing surfaced it in plain words.
The stuck detector (ADR 0091) records findings every 300 s, but nothing showed them next to the
campaigns they concern.

## Decision

1. `tessera status --project-id P --owner-header H [--json] [--watch SECONDS]` reads only
   existing routes, with the caller's credential, and only with `GET`:
   `/projects/{p}/campaigns`, `/projects/{p}/salad-slots` (ADR 0241 ledger, already scoped so
   holders of other projects are reduced to counts), `/campaigns/{id}` for a slot holder's
   campaign missing from the listing, `/campaigns/{id}/report` and
   `/campaigns/{id}/concurrency-limits` for each non-terminal campaign,
   `/projects/{p}/campaign-stuck?status=open`, and `/operator/health`. Its transport refuses any
   other method. It contacts no provider and writes nothing.
2. Each read is optional. A refused or missing read becomes a `notices` line (`/operator/health`
   is owner-only, so an agent credential gets "needs the owner credential; skipped"); the rest of
   the view still renders. Missing fields render as unknown rather than as zero.
3. The view, in plain words with no internal codes in the text form: one line per active campaign
   (running with the number of running stages, or waiting with why and what unblocks it), stage
   counts, spend against cap and hold, failed stages and earlier attempts that were retried, the
   slot line (held of width, free, the binding limit or why new starts wait), one line per held
   slot, the open stuck findings with how long they have been seen and the next step, and health
   alerts. `--json` returns the structured view (`schema: tessera.status.v1`), which keeps the
   codes for tools.
4. A slot held by an unconfirmed (`unknown_unreconciled`) attempt of a terminal campaign gets its
   own line naming the campaign and its state, the stage, the age, that it takes one slot of the
   width though nothing runs, and the next step (a person's `reconcile-retryable` or
   `reconcile-unclaimed-attempts`; if both refuse, a platform fix). The age is the holder's
   `age_seconds` (or `held_since`) when the ledger provides it, and otherwise is labelled as the
   time since the campaign last changed. A holder's `next_step`, when present, is used as is.
5. `--watch SECONDS` (at least 30) re-reads and prints only when the view changed; ages and the
   clock are excluded from the comparison, so a waiting campaign prints once, not every interval.

## Not included

- **Acting by the on-platform agent.** `tessera-stuck-loop` stays off by default and still only
  offers findings. The acting step in the addendum is control's, not the agent's.
- A per-slot holder age from the ledger. Another lane adds it; this view renders it when present.
- An ETA. Stage durations are not yet reliable enough to estimate one.

## Addendum (2026-12-12): the stuck scan may act on one safe class

### Decision

6. `tessera serve --campaign-stuck-act off|dry-run|on` (default `off`) and
   `--campaign-stuck-act-limit 1-10` (default 2). The mode is the kill switch: `off` schedules
   nothing, reads nothing and writes nothing. The step runs in the scanner thread after each scan
   pass, so it never runs when `--campaign-stuck-scan-seconds 0`. Changing the mode needs a control
   restart, which keeps running Salad routes.
7. **Authority.** The step uses no new credential and no API key, and it is not the on-platform
   agent. It acts as the principal the campaign runner already acts as for that campaign (its
   approver, else its submitter, `grant_release.campaign_actor`), and only when that principal is
   an owner principal under ADR 0202 (`Store.owner_access`). Otherwise the outcome is
   `actor_not_owner` and the step does nothing. It calls the sanctioned operator command's own
   store method, so the command's guards, transaction and idempotency row apply unchanged. The
   idempotency key is `stuck-act:<finding id>:<occurrence>`. The principal is the authority the
   request runs under, not the person who decided it: the request event itself carries
   `automatic: true` and `requested_by: campaign_stuck_act`, written in the request's own
   transaction (item 8), so no record reads as a person's decision.
8. **Classes.** The step considers only `open` findings with code `attempt_outcome_unknown` or
   `stale_execution_lease` whose evidence names an attempt that is still `unknown` and unsettled.
   Acknowledged findings are left alone because a person has them. At most 20 findings are
   evaluated per pass, oldest first.
   - `unclaimed_zero` (`reconcile-unclaimed-attempts`). It applies when the campaign is not
     finished and `assess_campaign` gives the attempt the verdict `reconcilable`. The step records
     the same `campaign.unclaimed_reconcile_requested` event the owner's command writes, plus
     `automatic: true` and `requested_by: campaign_stuck_act` (a store-only argument; no route can
     set it). The runner then unwinds the attempt at 0, releases the hold and requeues the stage
     under its own caps, and its `execution.grant_reconciled_unclaimed` and
     `campaign.attempt_unclaimed_reconciled` events say `automatic: true` with the same
     `requested_by`. Like the owner's request, it lifts the runner's per-stage automatic limit for
     that attempt only; the per-pass cap (item 10) and one action per finding occurrence bound it,
     and the step makes at most one such request per campaign stage: a later unclaimed attempt of
     a stage it already requested for is recorded `record_only` (`stage_lift_spent_needs_a_person`)
     and the owner's command is the exit. The
     runner's own lapsed-lease path uses this same unwind; there is no separate operator command
     for "requeue a lapsed lease". So a `stale_execution_lease` whose attempt is `unknown` takes this
     class.
   - `retryable_infra` (`reconcile-retryable`) is checked but never run, in any mode. It
     qualifies when the attempt has a Salad record, its grant is unresolved, control's records
     pass `retryable_refusal`, control's own read of the guardian's frame record is `stopped`,
     `reconciled` or `absent`, and the bound is within the grant. The step then records
     `record_only` with reason `closed_frame_needs_a_person` and the settlement the command would
     use (the hold, or 0 for `absent`), and `tessera status` shows the command. ADR 0216 item 3
     keeps this reconcile a person's, and its store records the caller as the reconciling person
     with no place for an automatic marker, so the step does not run it.
   Unclaimed is checked first because it settles at 0. A finding with a lease that lapsed on a live
   (non-`unknown`) attempt is `record_only` (`attempt_not_unknown`): the runner's own lapsed-lease
   unwind or a person handles it. Every other code is never considered.
9. **Audit.** Every outcome is a `campaign.stuck_action` event that names the finding id, its
   occurrence, the code, the mode, the class, the command, the outcome (`acted`, `would_act`,
   `refused` or `record_only`), the reason (the command's refusal sentence or a closed code), the
   attempt and grant, the settlement it would use, `automatic: true`, and for `acted` the requested
   attempt ids. A finding that was `acted` at an occurrence is not taken again at that occurrence.
   A `would_act` stops only further `dry-run` previews; in `on` it does not stop a real action, so
   moving from `dry-run` to `on` acts on what the preview listed. A refusal by the step's own
   checks, or a `record_only` outcome, is recorded once per occurrence and reason; a later pass
   still re-evaluates it. A refusal by the command itself (`refused_by: command`) is recorded once,
   and the command is not called again at that occurrence: no new record, no cap place, no reads.
   A recurrence of the finding (a new occurrence) is evaluated afresh.
10. **Cap.** At most `limit` findings per pass are `acted` or `would_act`. The rest are counted as
    capped, recorded nothing, and are considered on the next pass.
11. **Dry run.** `dry-run` makes the same checks, including the guardian read, and records
    `would_act` instead of calling the command. It changes nothing else.
12. **Visibility.** `GET /projects/{p}/campaign-stuck` adds `last_action`, the newest
    `campaign.stuck_action` at the finding's current occurrence, to each finding that has one. It
    is read with one query over the action events of the listing (by `events_by_type_cursor`,
    newest 500 at each finding's current occurrence, matched in the query so records of earlier
    occurrences never take a place), not one query per finding.
    `tessera status` shows it ("Automatic: ...") and, for `attempt_outcome_unknown`,
    `blocked_past_bound`, `stale_execution_lease` and `campaign_blocked`, the operator command to
    run.

### Amends ADR 0216

ADR 0216 treats the ways out of an `unknown` attempt as either automatic (the runner's unclaimed
unwind, under a per-stage limit) or a person's (`reconcile-retryable`, item 3, and the owner's
`reconcile-unclaimed-attempts` request that lifts that limit). This addendum changes one thing:
the owner's unclaimed request may now also be made by control's stuck step, under the campaign's
owner approver as authority, when the step is `on`. Such a request, and the runner's unwind of
it, are attributed to the step (`automatic: true`, `requested_by: campaign_stuck_act`), not to the
approver as a decision. Nothing else changes: `reconcile-retryable` and the ADR 0233 fresh-final
path remain a person's, and the outcome matrix's human list is unchanged.

### Limits

- The unclaimed request event, with its automatic marker, and its idempotency row commit in one
  transaction. The `campaign.stuck_action` record commits right after it in its own transaction. A
  crash between the two leaves a request whose link to the finding is the idempotency key; the
  request itself still says it was automatic.
- Evaluating `retryable_infra` reads the guardian's frame record once per finding per pass, at
  most 20 findings per pass, though it never acts on it.
- The 2026-12-12 phantom (an `unknown_unreconciled` attempt of a cancelled campaign whose frame
  never read closed) is refused by both checks, as it was by both manual commands. It stays
  `refused` and `tessera status` shows the commands.
- `on` has not been run against a live deployment. Only `dry-run` should be used there until a
  person has read its `would_act` records.

## Addendum (2026-12-22): fair turns for the acting step, and pauses in the stuck scan

### Context

The acting step took the 20 oldest open findings and only then passed over the ones already
handled. A refused or record-only finding stays `open`, so 20 of them, from any project, hid every
newer finding the step could have acted on. Separately, a campaign held by a pause (ADR 0061) was
reported as `no_progress`, although ADR 0091 excludes paused campaigns; a `submitted` campaign was
told to check provider capacity; and a person could not make an agent's pause their own.

### Decision

13. **Settled findings take no place.** A finding is settled at its current occurrence when it was
    `acted`, when the command itself refused it (`refused_by: command`), or, in `dry-run` only,
    when it already has a `would_act`. Settled findings are passed over before the bound of 20
    evaluations is applied. Action records are read in batches of 20 findings, only until the
    places are filled. `skipped` still counts the command-refused findings passed over.
14. **The rest take turns.** A refusal by the step's own checks and a `record_only` outcome never
    settle, because a later pass may find something else (a guardian frame that has closed). Each
    pass evaluates at most 20 unsettled findings in the order `first_seen_at`, id, starting after
    the last one the previous pass evaluated and wrapping around. When the action cap is reached,
    the next pass starts at the first capped finding. So with U unsettled findings, A of which the
    step could act on, each is reached within about `ceil(U/20) + ceil(A/limit)` passes, and none
    is dropped from re-evaluation. This replaces "oldest first" in item 8; items 9 to 11 are
    unchanged. A finding whose action raises does not hold the first place in the next pass.
15. **The starting point is in memory**, one per control database, with no schema change. After a
    restart the first pass starts at the oldest finding. A control that restarts before each round
    of turns completes could therefore reach newer findings late.
16. **A paused campaign is not "no progress".** While `campaign_steering.paused` is set, a
    `running` or `stopping` campaign gets no generic `no_progress` finding, and one already open
    resolves at the next scan. Resuming rewrites the campaign row, so its idle time counts from the
    resume. Everything else is still reported for a paused campaign: unknown attempts, stale
    leases, the other codes, and the two `no_progress` variants with their own subject and action
    (bookkeeping held past its replays, ADR 0237; operator holds, ADR 0304), because a pause
    neither causes nor clears those. A pause does not hold a cancel, so a `cancel_requested`
    campaign that stops moving is still reported.
17. **A submitted campaign gets its own advice.** The generic `no_progress` finding of a `submitted`
    campaign suggests `approve_or_cancel_the_submitted_campaign`. The code is unchanged. A finding's
    `suggested_action` now follows the latest scan, also when it reopens, so the advice does not
    outlive the approval; it is not evidence and is not covered by the receipt digest.
18. **A person may take over an agent's pause.** `pause` by a person on a campaign an agent paused
    succeeds: `paused_by_role` becomes `human`, the reason and `paused_at` become the person's, the
    revision moves, and the `campaign.paused` event adds `takeover: true` and
    `previous_paused_by_role: agent`. The agent can then no longer resume (ADR 0061). The revision,
    status and authority checks run first, as for any pause. `pause_count` does not change: the hold
    is continuous, and the runner records its waiting event once per stage and count. Every other
    second pause (person over person, agent over agent, agent over person) is still refused.

### Limits

- A pause does not touch attempts already running (ADR 0061). One that hangs while the campaign is
  paused is reported only through the other codes, such as `stale_execution_lease`.
- `docs/campaign-stuck.md` and `docs/campaigns.md` still need this wording; a later integration step
  updates them.
