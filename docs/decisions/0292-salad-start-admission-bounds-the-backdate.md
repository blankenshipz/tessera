# ADR 0292: A Salad group that was never started is not a run; the start check uses the guardian's remaining bound

## Status

Accepted. Guardian `reservations.start_admitted_at` column added in place (no control schema
change, no control migration, no spec, plan or contract digest change). Amends
[ADR 0291](0291-salad-live-check-charges-billed-time.md) point 4 and the guardian's accrual
backdate. The guardian's reserve admission, running cap, budget fence and stop paths are
otherwise unchanged. Both the guardian and the control service must be restarted to get the
whole change; either one alone is safe (see "Mixed versions").

## Context

Smoke A5 (2026-12-12, 0.20 USD/h, 600 s, 10-cent hold, 8 guardian frames) passed the ADR 0291
cost check at create (5.91 c) and was refused at start: `exposure cap below billed bound: need
12 c, hold 10 c`. A group had already been created; the full hold was settled provisionally.

Two things combined.

1. **The guardian backdated accrual on a group that had never been started.** In `_observe`,
   a bound frame whose group reads `stopped` with all instance counts zero was taken as "it may
   have run and stopped between two polls", and `first_running_at` was set to now minus the
   admission gap (344 s at 8 frames). A group created with `autostart_policy=False` and not yet
   started reads exactly like that. Every route that the guardian reads between create and
   start was marked this way.
2. **The live check read any `first_running_at` as "a run already seen"** and charged the whole
   remaining route deadline (ADR 0291 point 4): 0.20 x about 2000 s = 11.1 c. The guardian's
   own start admission (`ready` -> `_budget`) charges `accrued + rate x _billed_remaining`,
   here 376 s = 2.1 c, and would have admitted the start.

The backdate had a second effect. Until an instance is itself seen running, the guardian's stop
deadline is `first_running_at + running_seconds`. With the backdate that left
`workload + 120 - 344` seconds from the pre-start read for allocation plus the image pull:
376 s for a 600 s stage (1576 s for 1800 s, 3376 s for 3600 s), instead of the route deadline
with its 1500 s provisioning allowance. The frame also accrued from that read on, through
allocation and pull, which Salad does not bill.

## Decision

### A. The backdate needs an admitted start (root cause)

The question was whether the guardian can tell "created, start never sent" from "may have run
between two polls" with a change that is small and fails closed. It can.

- The trusted server asks the guardian for `ready` before every provider start
  (`salad_server.preflight` and the pre-send recheck), and a start is only sent after the
  reply. A `ready` on a frame that is already bound (it has its `provider_id`) is therefore the
  only admission a start can follow. The guardian now records the first one in
  `reservations.start_admitted_at`, in the same transaction that records `last_ready_at`,
  decided on the stored binding. It is only ever set.
- `_observe` backdates a stopped, empty read only when `start_admitted_at` is set, and never to
  before it: `first_running_at = max(start_admitted_at, min(now - gap, last_unseen_at or now))`.
  The condition is evaluated inside the UPDATE, not on the row read before the provider read,
  so an admission that lands during the read is honoured.
- With no start admitted, the stopped empty read is positive evidence that nothing runs, and
  advances `last_unseen_at` like a pending read does. Nothing accrues, and the stop deadline
  stays the route deadline.

Why this is fail closed for real spend:

- It rests on the same rule the guardian already uses for creates (ADR 0205: a reservation
  that never answered `ready` cannot have sent a create). No new trust is added.
- A group can only run without a start if it was created with autostart. The guardian's own
  group read refuses a group whose `autostart_policy` is not the approved `false`.
- A run that is ever seen (`running` read, `begin-once`) sets `first_running_at` as before; that
  path does not look at `start_admitted_at`.
- After any start admission the old backdate applies in full, bounded below only by the
  admission time, before which no start existed.
- A frame bound before the column existed gets `start_admitted_at = 0` when the column is
  added: it may already have been started, so it keeps the old backdate with no lower bound.

Not chosen: the provider's group or instance history. The guardian's read carries the group
state and current instances only, and what Salad reports for a group that ran and stopped is
not something this repository has evidence for.

### B. Status reports the guardian's remaining bound; the live check uses it

- `status` adds `billed_remaining_seconds = max(0, _billed_remaining(row))`, the number
  `_budget` charges at `ready` and on every heartbeat, and `start_admitted_at`. Both additive.
- `salad_live_check._billed_bound_seconds`: when `first_running_at` is set and
  `billed_remaining_seconds` is a finite number in `[0, remaining]`, the bound is
  `min(remaining, billed_remaining_seconds + admission_gap_seconds(frames))`. Otherwise (field
  missing, malformed, out of range) the whole remaining deadline is charged, as before. A frame
  accruing over a pulling instance still gets the whole deadline, because that is what the
  guardian's own function returns for it.
- The cost check moved unchanged into `_require_exposure_within_cap(state, status, cap, now)`
  so that a test can run it on a real guardian status.

B is needed with A: the start preflight's `ready` comes before the live check's status read, so
a guardian pass between them can still backdate (see "Residual").

## Consequences

Start check at 8 guardian frames (need in cents; all pass). "Guardian" is what the guardian's
own `ready` charges in the same state.

| rate | stage / hold | b3e27734 | never started (A) | stopped read 5 s after start admission | old backdate with B only | guardian (A) |
|---|---|---|---|---|---|---|
| 0.20 | 600 s / 10 c (a5) | 11.1 refused | 5.91 | 5.88 | 4.00 | 4.00 |
| 0.20 | 600 s / 8 c | 11.1 refused | 5.91 | 5.88 | 4.00 | 4.00 |
| 0.20 | 1800 s / 15 c | 17.8 refused | 12.58 | 12.55 | 10.67 | 10.67 |
| 0.20 | 3600 s / 26 c | 27.8 refused | 22.58 | 22.55 | 20.67 | 20.67 |
| 0.22 | 600 s / 8 c | 12.2 refused | 6.50 | 6.47 | 4.40 | 4.40 |
| 0.22 | 1800 s / 15 c | 19.6 refused | 13.84 | 13.80 | 11.73 | 11.73 |
| 0.22 | 3600 s / 26 c | 30.6 refused | 24.84 | 24.80 | 22.73 | 22.73 |

The b3e27734 column is the a5 note's figure at about 95 s into the lease; the others are
asserted by `tests/test_salad_start_admission_backdate.py` against the real guardian.

Seconds the guardian leaves for allocation plus image pull before a `deadline` stop, from the
pre-start read at 8 frames, until an instance is itself seen running:

| stage | before | after, no start admitted or start seen cleanly | after, stopped read t s after start admission |
|---|---|---|---|
| 600 s | 376 | route deadline (2100 s from lease issue) | 720 - t |
| 1800 s | 1576 | route deadline (3300 s) | 1920 - t |
| 3600 s | 3376 | route deadline (5100 s) | 3720 - t |

- A created, never-started group that is then cancelled has a guardian estimate of 0, not the
  seconds between the pre-start read and the stop. Settlement rules are unchanged.

### Residual, stated plainly

A guardian pass can read the group still `stopped` after the start was admitted (the start
preflight's `ready`) and before the provider shows the start. That read cannot be told from a
run that stopped between two polls, so it backdates, now to the admission instead of 344 s
before the read. For such a route, until the instance is seen running:

- the stop deadline is the admission plus the running window (third column above), not the
  route deadline;
- the frame accrues through allocation and pull. By `_budget`'s arithmetic (not separately
  tested) the guardian fences on cost when allocation plus pull exceeds
  `hold x 36 / rate - (workload + 120)` seconds: 720 / 780 / 960 s at 0.20 USD/h and
  589 / 534 / 534 s at 0.22 USD/h for the three main-round stages.

How often a pass lands in that window was not measured. Closing it needs the guardian to know
that a start was actually sent or acknowledged, which is a contract change between the trusted
server and the guardian and is not done here.

### Seen while doing this, not changed

- A backdated interval that lies before the frame's last accounting is never added to
  `accrued_cents` (`_account` charges from `max(accounted_at, first_running_at)`, and a loop
  pass accounts before it observes). The backdate shortens the remaining bound and the stop
  deadline; it does not add the gap to the estimate. Unchanged.
- A group-level `running` read over an instance that is still `creating` starts accrual with
  no running cap, and `_billed_remaining` is then the whole route deadline. At 0.20 USD/h with
  a 10-cent hold that is over the cap (test
  `test_a_frame_accruing_over_a_pull_is_charged_the_whole_deadline_by_both`), so the guardian
  would fence such a frame. Whether Salad reports that shape during an image pull was not
  observed here. This predates ADR 0291 and is not changed.

### Mixed versions

- New guardian, old control (b3e27734): a never-started group has no `first_running_at`, so the
  ADR 0291 check passes; only the residual case above still charges the whole deadline.
- Old guardian, new control: no `billed_remaining_seconds` in the status, so the whole deadline
  is charged, exactly as b3e27734 does.
