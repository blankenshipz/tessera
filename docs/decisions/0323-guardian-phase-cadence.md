# ADR 0323: Guardian poll cadence by frame phase

## Status

Accepted (guardian part). Ships **on**: constants, no setting. No schema, migration, reply shape
or digest change; `unseen_run_gap_seconds`, holds and liveness bounds are unchanged. Billing can
only be counted earlier, never later. Takes effect when the guardian (the Salad safety service) is restarted; control, the executor and the runtime image are unchanged and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. The stop-confirmation window is counted from the first stop intent
  the running process saw, so a restart begins a new 20 s window for a frame already stopping.
- **Mixed versions.** Nothing outside the guardian sees the cadence; control's missed-poll bound
  is respected through the measured-pace guard.
- **Rollback.** Restart the previous guardian. Backdated start times already stored stay; they
  only ever charge more.

## Context

The guardian's loop polls every bound frame every 5 s whatever its phase. Most of a launch is
spent allocating and pulling the image, when nothing is billed, so those reads buy little.
A stopping frame, on the other hand, benefits from a faster confirmation.

## Decision

- Constants, no settings: `RUNNING_POLL_SECONDS = 5`, `PRESTART_POLL_SECONDS = 15`,
  `STOP_CONFIRM_POLL_SECONDS = 2`, `STOP_CONFIRM_FAST_SECONDS = 20`.
- 15 s only for a bound, `armed`/`armed`, non-recovery frame that never ran or began, has no
  input/output request and no pending or uncertain allocation, and whose read this tick
  positively showed nothing running. A failed, empty or ambiguous read keeps 5 s. A frame
  that ever ran stays on 5 s for life.
- Stopping frames are confirmed every 2 s for 20 s from the first stop intent this process
  saw, then 5 s. The read backoff still wins when longer; the `urgent` bypass and the
  outputs-complete immediate poll are unchanged.
- Measured-pace guard: a 15 s frame is ticked anyway when
  `(now - last tick) + 2 * recent pass gap + 10 > missed_poll_seconds`.

## Billing and cap exposure

- The first running sighting backdates `first_running_at` to `last_unseen_at`, which only a
  positive not-running read advances, so the backdate is never later than the true start.
- `_account` accrues from `max(accounted_at, first_running_at)`, and `accounted_at` advances on
  every account pass even before anything runs. Backdating `first_running_at` alone would
  therefore not charge the backdated interval. On the first latch only, `accounted_at` is
  moved back to the same instant (`MIN(accounted_at, backdate)`); nothing accrued before the
  first run, so this charges exactly the backdated time and only ever charges more. This is a
  deviation from the design's "accrual arithmetic other than the two backdate expressions";
  it is what makes the design's proof that billing is never under-counted hold.
- The same holds at the third site that sets `first_running_at`: a group read stopped and
  empty after a start was admitted, without ever being seen running (`_observe`'s terminal
  branch). It may have run and stopped between two polls, so `first_running_at` is backdated
  by at least the admission gap (never to before the start admission) and `accounted_at` is
  moved back to the same instant. Without that the backdated interval was charged 0 seconds,
  and a frame already stopping froze the 0. That site was missed at first (it under-counted in
  v0.149.0 too, with a 5 s window; the 15 s cadence widened it).
- With no unseen poll, the fallback is `MIN(now - admission_gap, start_admitted_at)` (a legacy
  `start_admitted_at` of 0 is ignored), closing an under-charge when every earlier read
  failed for longer than the gap. `begin-once` uses the same expressions.
- The running cap keeps today's worst case: on the first latch `seen_running_at = now - shift`,
  `shift = min(max(0, now - last_unseen_at - 5), 30)`, 0 with no unseen poll. After a 5 s
  interval the shift is 0.

## Consequences

- A run can lose up to 10 s (25 s with a deferred poll, at most 30 s) of its upload grace.
  This narrows the earlier note that a backdate never cuts a run short.
- `unseen_run_gap_seconds` stays `60 + 16(n-1)`; holds, liveness bounds, the guardian's own
  clocks and `ALLOCATION_CONFIRM_GAP_SECONDS` are unchanged. `_budget` still fences a sighting
  that cannot fit the hold.
