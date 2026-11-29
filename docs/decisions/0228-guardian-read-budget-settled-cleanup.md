# 0228 — The Salad guardian shares one list read per pass, keeps a resolution on a failed watch read, and deletes settled groups

## Status

Accepted. Amends ADR 0041 section 7 (the lost-create late-group watch) and ADR 0205 (the
pre-create retries). Replaces the "live deletion is not available" limitation of the settled-group
cleanup for campaign frames. The safety service gains three columns, added in place like its
earlier ones. Control's database schema is unchanged, so there is no migration.

## Context

When a project holds 100+ Salad container groups, the guardian became saturated:

- Every watched lost-create frame made its own absence read: an exact-name read plus a
  project-list read of up to 4 MiB. The list is never complete at 100+ groups, so those reads
  could never prove absence.
- A watch read that failed or timed out voided the frame's resolution. The frame then counted
  as open again and blocked creates, and its re-resolution made further reads. Seven
  reconciled frames restarted their watches this way.
- Status reads took 4.5–6 s. Admin requests wait for the loop pass, so reserves timed out
  before any create was sent. Control recorded these only as "create not sent".
- No settled group was ever deleted, so the list kept growing. Operators deleted groups by hand.

## Decision

1. **One shared list read per pass.** The transport gains `list_groups` (one list read:
   `complete`, `partial`, or a failure) and `read_name` (one exact read of the reserved name).
   A guardian pass reads each project's list at most once and shares it with every frame.
   - A complete list without the name decides a watched frame with no read of its own.
   - A name in the list is a group seen.
   - A partial or failed list is never absence. The frame keeps its prior resolution, and only
     its exact-name read (one per pass, the existing absence slot) can tell more.
   - Lost-create resolution keeps its preconditions: an exact 404, plus a complete list for the
     automatic paths or a reached list for the operator path. The list part now comes from the
     shared read.
   - An unresolved never-bound frame skips its exact read when the pass already holds a complete
     list without its name.
   - The worst-case pass request count is unchanged: one list read and one exact read.
   - The list API has no page or cursor parameter, so "paginated" means one bounded page, marked
     complete or partial.
2. **Pass budget.** Absence and watch reads start only while the pass is younger than
   `ABSENCE_PASS_BUDGET_SECONDS` (6 s). A deferred read only happens later: it never releases or
   voids anything. Stop, poll and cap paths are not budgeted.
3. **Bounded clock for failed watch reads.** A watch read that failed, timed out or was
   malformed learned nothing about the provider.
   - The frame keeps its resolution. The read is retried every 15 s, and a deduplicated
     `lost_create_watch_read_failed` event records the failures. The watch state is `retrying`.
   - After `WATCH_READ_FAILURE_CLOCK_SECONDS` (30 min) without a successful read, the frame
     enters the named watch state `needs_operator`. It gets the event
     `lost_create_watch_needs_operator` and a frame-record row, and it counts as an open frame
     again (fail closed).
   - Reads continue, even past the 24 h watch. A successful read returns the frame to `ok`
     (`lost_create_watch_recovered`).
   - An operator `reconcile` with a fresh exact 404 and a reached list also clears it
     (`operator_lost_create_watch_cleared`).
   - Only a group actually seen voids a resolution.
   - Status shows `lost_create_watch: {state, failing_since, clock_seconds}`.
4. **Automatic deletion of settled groups.** Control's Salad provider sweep (off switch
   `settled_group_cleanup`, default on) selects attempts that meet all of these:
   - settled, with a settlement receipt and no held cents (an unconfirmed bounded hold is held);
   - outputs collected and verified, or terminal with nothing to collect;
   - no live lease;
   - the guardian's own read shows `stopped`.
   For each one it sends the guardian `delete_settled_group`, at most a few per sweep. The
   guardian deletes only on a fresh loop, and only if every check below passes:
   - the frame is bound and its own status is a self-confirmed `stopped`;
   - there is no allocation uncertainty, cost escalation or held input ticket;
   - a fresh exact read of the bound UUID shows `stopped`, with complete zero counts, no
     instance and no pending change.
   If they pass, it sends one DELETE and receipts the 202: the column `group_deleted`, the event
   `settled_group_deleted` and a frame-record row. The reply carries the event sequence and the
   digest of the receipt, which control records in its own event.
   Every other outcome is a closed refusal with no provider effect. A DELETE that was not
   confirmed is recorded (`settled_group_delete_unconfirmed`) and the group is kept. Anything
   uncertain is kept. Deleting a group releases no liability, budget or recorded cost.
5. **Pre-create on a busy guardian.** A busy guardian is one that gives `guardian_loop_unready`,
   `service_deadline` or `admin_deadline_exceeded`, or no answer at all.
   - It gets a bounded wait (`GUARDIAN_BUSY_WAIT_SECONDS`, 60 s, never past the launch
     deadline), still only while the route shows no launch effect.
   - Then the receipt names the refusal and the wait, and control defers the attempt as not
     started (`guardian_busy_before_create`) within the requeue bound, like the open-frame fence.
   - Past the bound it is `live_check_create_not_sent`, with the repeat count in the detail.

## Amendment: review round 2

- **Receipt reply.** The guardian's reply carries its receipt fields (`group`,
  `response_status`, `already_gone`, `deleted_at`, `read`, `accrued_cents`) next to the six
  required keys. Control accepts exactly that closed set, each field in its own shape, and
  refuses any other key.
- **Already gone.** A group-gone 404 on the bound UUID is an idempotent success, receipted once
  with `already_gone` and answered from the receipt afterwards with no provider read. It can come
  from the exact read before the delete (a group deleted by hand) or from the DELETE itself.
- **DELETE status.** Any acknowledged DELETE 2xx (200, 202 or 204) counts as a deletion, and its
  body is never parsed.
- **Minimum age.** `SETTLED_GROUP_MIN_AGE_SECONDS` (1 h) is one constant. The guardian enforces
  it from its own first `terminal` frame-record row, and control applies it to the frame's
  settlement `closed_at` only to skip early calls. By then the post-stop events and
  container-log reads are long done. A frame with no `terminal` record is refused as too recent
  on every request (no provider read, fail safe), so its group is never cleaned up
  automatically and has to be deleted by hand.
- **One transaction.** The delete event, its frame-record row and the stored receipt (with the
  event sequence and digest) commit together.
- **Deferred reads.** A watch read deferred by the pass budget for a whole watch interval
  counts on the failure clock, so a budget that is always spent still reaches `needs_operator`.
- **Fence during outages.** This decision loosens the open-frame fence during a provider
  outage. A frame with failing watch reads stays uncounted for up to 30 minutes, where before it
  counted at once. The per-run hold of an automatic lost-create resolution stays committed for
  the whole 24 h watch.

## Consequences

- With fewer than 100 groups (which cleanup keeps us at), one list read per watch interval
  serves every watched frame.
- A slow provider stretches a pass by at most one list read and one exact read for absence
  work. Admin IPC is answered between passes.
- A provider outage longer than 30 min makes watched frames count as open again: fail closed,
  named, evented and self-clearing.
- A transport without `list_groups`/`read_name` keeps the per-frame `read_absence`, with the
  same bounded clock.
