# ADR 0288: The guardian closes frames of unknown attempts; provider reads say what failed

## Status

Accepted. Narrows [ADR 0228](0228-guardian-read-budget-settled-cleanup.md) and
[ADR 0238](0238-guardian-pass-structure.md) (the lost-create margin and its
needs-operator state) and [ADR 0287](0287-guardian-orphan-frame-release.md) (which left "a
ready-admitted frame whose create was never sent still waits for the deadline margin" open).
Amends [ADR 0235](0235-presend-failure-classes.md) (two rows added to the preflight budget table).
No control schema change and no migration; the guardian's tables are unchanged.

## Context

An attempt can end `unknown` when control never learns its provider group: the create was
admitted (`ready`), the settle read failed, so the executor could not record the group identity
and gave up on the stop (`group_identity_unrecorded`). The guardian frame for it is never bound.
It stayed open until route deadline + `LOST_CREATE_MARGIN_SECONDS`, and for ever when its
absence could not be proven (reads failing, a partial project list), so `reconcile-retryable`
refused ("The guardian has not closed this frame"), and the blocked campaign held a route slot
and an open-campaign place. Separately, the fresh provider preflight folded a 2 s timeout and an
HTTP 4xx into one `ProviderReadUnavailable` with no status, failed the attempt permanently on
one slow read, and the guardian's pass metrics could not be read without a host session.

## Decision

1. **Provider-confirmed close anchored on the last `ready`.** `ready` is refused once recovery
   is set and recovery is never cleared, so for a recovering frame `last_ready_at` is the last
   create admission there can ever be. The lost-create absence reads (exact-name 404 and a
   complete project list without the name, unchanged) may now make such a frame terminal at
   `min(route deadline, last_ready_at) + LOST_CREATE_MARGIN_SECONDS` instead of the route
   deadline + the margin. The margin is unchanged and still covers the dispatch chain and late
   provider materialisation. A frame not in recovery keeps the deadline anchor. A group read
   by name is bound and stopped as before (closed `stopped`).
2. **Bounded deadline with a billing bound.** A never-bound recovering frame in the
   needs-operator lost-create state, whose last unconfirmed reason is a failed or incomplete
   read (`read_failed`, `list_partial`, `list_unavailable`, `malformed`), is closed by the
   guardian on its own clock once route deadline + `UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS`
   (3600 s, asserted to cover the lost-create margin plus one whole unconfirmed clock) has
   passed: verdict `reconciled`, reason `unconfirmed_deadline_held`, resolution kind of the
   same name. The record carries the never-0-cent marker (`zero_cost_refused`,
   `settle_floor: hold`) and `billing_bound_cents`, the frame's per-run cap. It is never closed
   when the frame is bound or recorded any sighting of a group (provider id, allocation,
   machine, running or output), when such a sighting voided its fast release, when the latest
   unconfirmed reason is not one of the four failed-read reasons, when the shared project list
   of the pass making the decision names the group, before the needs-operator clock has run,
   or before the margin; refusals are noted once per reason. There is no sticky "ever listed"
   flag: the check sees only the frame's latest absence reason and the current pass's list. A
   group listed on an earlier pass and missing from later reads is caught by the late-group
   watch, which voids the close, not by the close check. Control's request never closes it.
   The close frees a `max_open_billable_frames` slot (a closed frame no longer counts as open)
   until the watch re-flags it. The hold stays committed (`_late_watch_held`),
   and the late-group watch keeps reading the name: a group seen later voids the close and is
   bound and stopped, and a watch that cannot read for its clock counts the frame open again.
   Control's existing final refresh (ADR 0212) records the terminal final; `hold_floor`
   recognises `HELD_REASONS`, so `reconcile-retryable` settles at the hold, never at 0, and no
   automatic default accepts the reason (only `RECONCILE_PROVIDER` qualifies there).
3. **A sanctioned provider group-state read.** `tessera campaign salad-group-state
   --attempt-id ID` (`POST /campaign-attempts/{id}/salad-group-state`, owner) asks the one
   guardian holding the attempt's reservation (ADR 0280) for a new read-only admin action
   `group_state`. The guardian makes at most three GETs under its own alarms and a 10 s
   per-guardian rate limit, without spending the loop's lost-create read slot, and answers
   `exists`, `stopped`, `absent` or `unreadable` with instance count, provider status, read time
   and the identity used. A never-bound frame answers `group_identity_unrecorded` and uses the
   exact-name lookup. `absent` needs the lost-create proof; any error, timeout, partial list or
   ambiguity is `unreadable`. Nothing changes on either side. Every call, refusals included,
   writes one `salad.provider_group_state_read` operator audit receipt with no secret.
4. **Preflight failures name their status and are retried.** The transport records the exact
   HTTP status, a delta-seconds `Retry-After`, or the connection class (dns, connect, tls,
   read_timeout, reset) on `ProxyResult`, `ProviderReadUnavailable`, and the receipt's
   `prestart_failure.provider_read` and `prestart_settle_read` (beside `http_status_class`).
   The server re-reads the preflight on 429, 5xx, timeouts and connection failures within
   `PREFLIGHT_RETRY_BUDGET_SECONDS` (5 s), with exponential backoff, jitter and `Retry-After`
   capped at 2 s; each read keeps its own 2 s deadline and its own `observed_at`. Other 4xx are
   not retried. Budget rows: the read total fits the retry budget, and the retry budget plus the
   1 s recheck margin fits `DISPATCH_RECHECK_SECONDS`. A preflight still failing with no create
   sent is `infra_salad_provider_read_unavailable`, retried within `retry.infra_retries`; a 403,
   404 or `group_unsettled` stays as before. A 429 settle read counts as transient.
5. **Guardian pass gaps through control.** `pass_metrics` adds `open_frames` (counted at the end
   of each pass, from that pass's frames, as the reserve fence counts) and
   `max_open_billable_frames`. `GET /operator/health` gains a `guardian` section read from the
   guardian's health file (path and max age in an operator-owned `guardian-health.json` in the
   state directory; bounded, no-follow read): max and last pass gap, passes over the admitted
   gap, frame ticks over bound, open frames and file age. Missing, unreadable, malformed, stale
   or stopped files raise a critical `guardian_health_unavailable`; over-gap counts a warning.
   The example unit creates the health directory; the guardian must run with `--health-file`.
6. **Smaller items.** The ADR 0287 sweep asks the guardian first and writes its receipts in one
   short transaction per 10 answers with a 0.1 s pause between batches, never across a guardian
   call. The trusted server's fence refusal names its cause ("route stop requested" or "route
   reallocated").

## Consequences

- A ready-admitted, cancelled frame whose group never appeared closes about 15 minutes after
  its last `ready`, not after a long route window; the blocked `unknown` attempt can then be
  reconciled as retryable infrastructure at its hold.
- An unprovable frame frees its slot after the deadline margin and settles at its hold. If a
  group did exist unseen and ran past the route window, its excess is not in that bound; the
  late-group watch is the only further guard, and a later recorded charge adds the excess.
- A steering pause does not fence a leased route on any source path found; the likeliest cause
  of the observed "fenced" heartbeat is a receipt that set `reallocated`. The split message
  makes the next occurrence diagnosable. Not confirmed with live reads.
- Old guardians refuse `group_state`; the command needs a guardian redeploy.
