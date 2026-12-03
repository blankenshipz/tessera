# 0238 — The Salad guardian drains IPC between frames, sizes its liveness clocks to the pass gap it admits, and names a lost create it cannot prove absent

## Status

Accepted. Amends ADR 0041 section 7 (the guardian loop, lost-create recovery) and ADR 0228 (the
shared list read, the watch clock, the settled-group cleanup). The safety service gains three
columns, added in place like its earlier ones, and two optional configuration keys. Control's
database schema is unchanged, so there is no migration.

## Context

The safety service runs everything on one thread. `serve()` ran one full loop pass and then
answered **one** unix admin call. Heartbeats and `ready` are admin calls. The pass gap it
admits for four billable frames is 60 + 3 × 16 = 108 s (`unseen_run_gap_seconds`), and
admission and accrual already charge that gap. The stop clocks were shorter:

- The service's `heartbeat_silence` fired after 30 s without a heartbeat.
- The guardian's `control_disconnect` fired after 30 s (`heartbeat_seconds`), and its
  `missed_poll` after 2 × `poll_seconds` = 30 s between two ticks of a frame.

With 3–4 frames and 2–6 s provider reads, a pass outlasted those clocks, and heartbeats queued
behind passes at one call per pass. Healthy paid runs got liveness stops, and each stop also
cost an infrastructure retry.

`status` summed the total committed spend over every reservation ever recorded. That meant
accounting each reservation and reading its guardian status, on every status call.

A lost create whose project list is full (100+ groups, so `absent_partial`) could never be
proven absent automatically. Its resolution raised `lost_create_absence_unconfirmed` and the
loop moved on. The frame stayed reserved and recovering, counted as an open billable frame,
and was read again by name on every pass. It had no clock and no named state. A stopped frame
with no `terminal` frame record (stopped before records existed, or never asked for its
status) could never be cleaned, because its minimum age had no anchor.

## Decision

1. **IPC is drained between frames, on the loop thread, within a per-pass budget.** After each
   frame of a pass (except before the first), and after the pass, the service answers every
   pending unix admin call the budget admits:
   - The first call of a pass is always answered. That keeps the old one-call slot.
   - A further call starts only while the pass's IPC time is under `IPC_PASS_DRAIN_SECONDS`
     (the one-frame gap's slack: 60 − (2 + 10 + 20 + 12) = 16 s), and while the pass has
     answered fewer than `IPC_PASS_CALL_LIMIT` calls.
   - Worst case per pass is the budget plus one call (`ADMIN_ACCEPT_WINDOW_SECONDS`). That is
     the old slot plus the slack, asserted from the constants. So the admitted unseen-run gap
     is unchanged, and so is the cost it charges.
   - A call answered between frames is handled as outside a pass. It never shares the pass's
     read retry windows, shared group lists or absence budget.
   - Before the first call at a point between frames, the aggregate cap is enforced, as at the
     end of a pass. A `ready` answered mid-pass never sees an unenforced breach.
   - The loop tick (`loop_at`) is stamped before each call, because the loop is live and
     between frames. That tick is what `admin` judges freshness against (2 s) and what the
     reply returns as `observed_at`. Before this process has completed one pass, nothing is
     stamped.
   - Each frame now judges its clocks against its own start time, not the pass start. A
     heartbeat answered between frames is never later than the next frame's `now`.

   *Why not a separate IPC thread:* the service keeps one SQLite connection, in-memory per-pass
   state (retry windows, shared lists, read slots, the per-frame due times), and a guardian
   object that is not thread-safe. Serialising every store access behind a lock would touch
   every path, and a lock held across a provider read would bring back the same starvation.
   Draining on the loop thread keeps every existing invariant, needs no locking, and has a
   worst case that can be derived and asserted.

2. **Liveness clocks cover the admitted pass gap and the per-frame tick interval.**
   - The service's heartbeat silence (`heartbeat_silence_seconds`) and the guardian's control
     disconnect (`heartbeat_seconds`) default to
     `unseen_run_gap_seconds(max_open_billable_frames)`: 60, 76, 92 or 108 s. Heartbeats are
     answered between frames, so the start-to-start pass gap bounds them.
   - The guardian's missed-poll bound (2 × `poll_seconds` = `missed_poll_seconds`) is judged per
     frame, between two guardian ticks of that frame. Each pass starts one frame later (so the
     per-pass absence read slot goes round every frame), and once per cycle a frame moves from
     first in one pass to last in the next. Its two ticks are then one start-to-start gap plus
     most of the next pass apart: up to about twice the gap. The start-to-start gap alone does
     not bound it (four frames, passes near 108 s: about 108 + 80 s). The missed-poll bound
     therefore defaults to `frame_tick_interval_seconds(max_open_billable_frames)`, twice the
     gap clamped to `LIVENESS_BOUND_MAX_SECONDS`: 120, 152, 184 or 216 s. The rotation is kept.
   - Both are optional settings (`heartbeat_silence_seconds`, `missed_poll_seconds`). A value
     below its default refuses startup and the config check, with
     `heartbeat_silence_below_pass_gap` or `missed_poll_below_frame_interval`.
   - Neither may exceed `LIVENESS_BOUND_MAX_SECONDS`, which is twice the widest admitted gap.
   - `poll_seconds` is also the observation-freshness window in the guardian's `tick` (an
     observation older than it is not used for the tick's decisions). It grows from 15 s to
     half the missed-poll bound, 60–108 s. The risk is low: the observation the tick judges
     comes from the same tick's provider read, so it is seconds old.
   - The route deadline and the running cap are checked before these clocks and are unchanged.
     Admission already charges each run its whole per-run cap. So a longer liveness clock never
     lets billed time or spend pass what the deadline, the running cap and the cost caps
     enforce.
   - Bound workload calls (token bind, input, output) are still refused once the last
     heartbeat is 30 s old (`WORKLOAD_HEARTBEAT_FRESH_SECONDS`): a refusal, not a stop, and
     stricter than the stop clocks.
   - Assignments armed before the upgrade keep the clocks they were armed with.

3. **`status` sums final frames from their stored accrual.** A bound frame once seen final
   (guardian `stopped` or `reconciled`) is never re-armed, and its accounting writes nothing
   more. `_committed` remembers such frames for the life of the process and adds their stored
   `accrued_cents` from one query, without accounting them or reading their guardian status.
   The cost of a status, a reserve or the cap check grows with the open frames, not with every
   frame ever recorded. Lost-create-closed frames are never cached, because the late-group
   watch can reopen them.

4. **A lost create the service cannot prove absent gets a clock and a named state.**
   - The clock starts at the first eligible resolution attempt that ends
     `lost_create_absence_unconfirmed` or `lost_create_group_listed`.
     - Columns: `absence_unconfirmed_since` and `absence_unconfirmed_reason`. The reason is
       one of `list_partial`, `list_unavailable`, `read_failed`, `malformed`, `group_seen` or
       `group_listed`.
     - The clock start shows in status only; the frame's event log is unchanged until the
       named state below.
   - After `LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS` (30 min) the frame enters the named
     `needs_operator` state (`absence_needs_operator`). This writes, once, an event
     `lost_create_needs_operator` naming the frame, the reason, the start and the clock, plus
     a frame record.
   - Nothing is released. The frame stays reserved, recovering and an open billable frame, and
     keeps its hold.
   - In that state, its exact-name read and its resolution attempts back off: from the watch
     interval (60 s), doubling, to `LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS` (300 s). A
     name seen in the pass's shared list, even a partial one, is read at once.
   - Status reports `lost_create_absence` with fields `state` (`waiting`, `unconfirmed` or
     `needs_operator`), `unconfirmed_since`, `reason` and `clock_seconds`.
   - There are two exits. A later automatic proof of absence (a complete list) ends it. So
     does the operator attestation, which needs the existing fresh exact-name 404 and a reached
     project list.
   - Under the sent-create rule (an absent verdict for a create that may have been sent is
     never 0 cents), a partial-list attestation for a frame that admitted a `ready` (so a
     create may have been sent) is recorded with `zero_cost_refused: true` and
     `settle_floor: "hold"`, and enforced on both sides:
     - The guardian reports it `reconciled` with the closed reason `operator_lost_create_held`,
       which is not an absence reason, so its frame verdict is `reconciled`, never `absent`. Its
       hold stays committed in the guardian's total for good, not only for the 24 h watch.
     - Control's retryable reconcile (`reconcile_retryable`) never takes the 0-cent `absent`
       path for an attempt whose recorded guardian final carries that reason, whatever verdict
       the guardian record reads. The attempt settles at its hold through the bound checks
       (`guardian_bound`), or the route refuses it (for example `no_hold`). It is never settled
       at 0 cents.

5. **A settled frame with no terminal record is cleaned once proven settled.** The loop writes
   the `terminal` frame record when it first sees a bound frame final. A `delete_settled_group`
   request for a frame the guardian itself reports `stopped` with no terminal record writes
   that record and refuses `group_cleanup_too_recent`. The minimum age then runs from it. Every
   other cleanup precondition is unchanged, including the fresh exact read before the delete.
   Nothing is deleted before the frame has been proven settled for the full minimum age.

6. **Pass time is a recorded metric, and a pass over the gap is a finding.** The service keeps:
   - `last_pass_seconds`;
   - the start-to-start `last_pass_gap_seconds` and `max_pass_gap_seconds`;
   - the admitted gap, `passes_over_gap` and the IPC calls of the last pass;
   - per frame, the longest interval between two ticks of one frame in the last pass and
     overall (`last_pass_max_frame_tick_seconds`, `max_frame_tick_seconds`), the bound it is
     judged against (`frame_tick_bound_seconds`, the missed-poll bound) and
     `frame_ticks_over_bound`. The pass gap is start-to-start only and never shows the
     rotation's per-frame interval.

   The health file carries them as `guardian_passes`. A gap over the admitted one is counted,
   kept as `last_over_gap` (gap, admitted gap, frame count, time) and journalled as one
   closed line, and the health file is written at once. A frame tick over its bound also
   writes the health file at once. A finding never stops or releases
   anything by itself.

## Consequences

- Healthy runs are no longer stopped for a slow pass, including a frame moved from first to
  last by the rotation. A controller that is genuinely silent is still stopped, now within the
  admitted gap instead of 30 s; a frame whose ticks genuinely stop is still stopped as
  `missed_poll`, within twice the gap. The extra silence or poll time is inside the per-run cap
  that admission charges, and the route deadline and running cap still stop first.
- The HTTPS workload channel still answers one request per pass, as before. Its requests are
  bounded by `CHUNK_REQUEST_SECONDS` in the gap.
- A heartbeat's own rate read still costs one provider read per call. With very slow reads,
  the IPC budget answers fewer calls per pass. The budget, not the queue, decides, and an
  unanswered call is answered in a later pass.
- Lost creates that wait on a full list are now visible, with a clock and an exit. They are no
  longer silent.
