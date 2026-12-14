# Event-bounded cuts and a plan-declared test-input tail

## Status

Number: unassigned (the integrator assigns it at merge). Accepted; implemented on this branch. It narrows
the dated-rows cut contract (ADR 0199) and the fold availability rules of the research base
(ADR 0192, section 12.1). No schema migration.

## Context

A fold's declared test input must be available no later than the fold's test end: for day keys,
the next midnight UTC after the last test key (`availability._lock_window`, checked in
`_check_inputs`). A dated-rows cut proves its availability as its `as_of`
(`dated_rows.cut_available_at`), and a cut holds exactly the rows whose `known_at` is at or
before `as_of`.

A daily-bar connector stamps the bar's prices at the end of the extended session, 20:00
America/New_York (`hdnet.DAY_END`). That is 00:00 UTC the next day in daylight time and 01:00
UTC in standard time. So:

- June fold (last test key on a daylight-time day): the last bar is known exactly at the test
  end; a cut at the test end holds it and is admitted.
- December fold (last test key on a standard-time day): the last bar is known one hour after the
  test end. A cut at the test end is admitted but lacks the last bar; the earliest cut that holds
  it is refused `as_of_after_fold_test_end`. The characterisation test
  `tests/test_fold_input_tail.py` records both cases.

Settlement makes the gap wider. Revisable quantities (`volume`, `vwap`, `transactions`) are
stamped at min(download, day end + 28 days) and corporate events (`dividend`, `split`) at
min(download, day end + 90 days) (`hdnet.SETTLE_QUANTITIES`, `SETTLE_EVENTS`). An honest cut at
the test end therefore lacks the last month of settled volume and the last quarter of events,
even though those rows describe test-window days.

The only knob today is `as_of`, which bounds knowledge time and row dates together. The fix must
separate them without weakening any refusal for an input that does not ask for it.

## Decision

### A. Event-bounded cut

`write_cut` (and the `as_of_cut` request through `research_data_api` and
`research_data_commands`) takes an optional `event_bound`, a UTC day `YYYY-MM-DD` or an instant
`YYYY-MM-DDTHH:MM:SSZ`.

- A row's **event date** is its `event_time` (the observation or effective time of the key), not
  `known_at` or `recorded_at`. A day bound admits a row when the UTC date of `event_time` is on or
  before the bound; an instant bound admits it when `event_time` is at or before the bound.
- Rows whose event date is after the bound are excluded whatever `as_of` is. `as_of` still limits
  knowledge time exactly as today; `superseded_at` is still computed only from releases knowable
  at `as_of` and from keys inside the bound.
- The manifest (`dated-rows.json`, already free-form canonical JSON) gains, only when the bound is
  set: `event_bound` and `row_date_coverage` = `{"first": ..., "last": ..., "rows": n}` over the
  cut's rows, plus the same per `source` when the cut lists sources. Both are recomputed from the
  rows by `cut_available_at`, which refuses a cut whose rows pass its own `event_bound` or whose
  coverage does not match.
- `cut_available_at` still returns `as_of`. Availability is knowledge time; the bound is a
  separate, checkable claim.
- A cut without `event_bound` writes a byte-identical manifest to today's (no new keys, no null
  keys) and behaves exactly as today. Existing cuts and snapshots are unaffected.

### B. Plan-declared test-input tail

The purged walk-forward policy record (`split_policy.PurgedWalkForward.policy_record`, encoded in
the lock's `policy` partition) gains an optional `test_input_tail_days`: a non-negative integer of
calendar days. It is omitted when zero or unset, so every existing policy partition, lock
digest and plan digest is unchanged, and `verify_policy_partitions` rebuilds it exactly like the
other keys. Calendar days, not sessions, because it bounds knowledge time (a settlement lag is
declared by vendors in calendar days) and the core has no session calendar for instants.

A declared test input of a fold stage may then be available after the fold's test end, up to
test end + `test_input_tail_days`, only when all of these hold:

1. it is a dated-rows `as_of_cut` snapshot with `event_bound` (read through the snapshot's
   verified manifest, not a client-declared value);
2. `event_bound` is no later than the **label limit**: the `label_horizon`-th session after the
   fold's last test key. The session is read from the lock's own members: the `embargo` keys after
   the last test key are the calendar's next sessions (the lock is verified against the
   calendar). If the lock does not list that many sessions after the test window, the limit
   falls back, for day keys, to last test key + `label_horizon` calendar days, which is never
   later than the true session limit; for timestamp (instant) keys, whose sessions may be less
   than a day apart, it falls back to the last test key itself. With `label_horizon` 0 the
   limit is the last test key. `label_horizon` here is the smaller of the lock's and the plan's
   declared `label_horizon_sessions` (a lock may purge more, never widen a test input);
3. `event_bound` is before the policy's sealed window start (otherwise
   `as_of_after_sealed_window_start`).

A bound past the label limit is refused `as_of_after_fold_test_end`. An input available after
test end + tail is refused `as_of_after_fold_test_end`, as is any input without an event bound
that is available after the test end: every refusal that exists today keeps its code and
condition.
An event-bounded snapshot holds only `dated-rows.json` and `dated-rows.jsonl`; a cut that
declares an event bound and whose snapshot holds any other file is refused with the new code `test_input_snapshot_not_bare_cut`,
because that file has no event bound.

**Sealed-window ceiling.** For an event-bounded test input admitted under the tail, the sealed
window ceiling applies to the event bound, not to knowledge time. The campaign `as_of` ceiling of
`_check_plan_window` moves from the sealed window start to sealed start + tail only when the plan
declares a tail; any input available after the sealed window start must then be an admitted
event-bounded test input, and everything else available after the start is refused
`as_of_after_sealed_window_start` as today.

**The tail is the plan's, not the lock's.** Core reads `test_input_tail_days` and
`label_horizon_sessions` directly from the module's `split_policy` hook (the locked plan). A
lock's tail is honoured only when the plan declares the same tail; a lock carrying a tail the
plan does not declare, or a different one, gets no tail (today's refusal). A plan that cannot
be read declares no tail. The `as_of` ceiling uses the plan's tail and reads no lock. Core
refuses any tail above 120 days.

Training inputs keep their training-end cap; aggregating and unbound stages keep their caps. A
stage that declares `test_inputs` still cannot feed a fold stage (`_check_test_input_feeds`).

## Consequences

- A December fold can hold its last bar and its settled quantities and events for test-window
  days, without any row dated after the label limit and without moving connector stamps.
- Cut manifests grow two keys only when asked; old readers ignore them, and the derived
  availability is unchanged, so admission records and receipts keep their meaning.
- Admission reads one more manifest field and one more lock partition; a malformed bound or
  coverage fails closed.
- A plan that wants the tail must declare it before locking; adding it later changes the policy
  record and so the lock, which is the intended cost.

## Rejected alternatives

- **Stamping an earlier `known_at`** (for example 00:00 UTC, or day end in UTC) to fit the cap.
  It claims the bar was knowable before it was; a false available_at is the failure the gate
  exists to prevent.
- **Moving the cap by a fixed hour** (test end + 1 h). Fixes only the daylight-saving case, not
  settlement tails, and silently admits any row stamped in that hour, whatever its date.
- **Widening the cap for all test inputs.** Admits plain cuts that hold rows dated after the test
  window (future returns) and loses the per-row date guarantee.
- **Recording coverage in a new column or table.** Needs a migration; the cut manifest already
  carries the cut's verifiable claims.

## Migration

None. The bound and coverage live inside the existing cut manifest JSON; the tail lives inside
the existing `policy` partition of the split lock, omitted when unset.

## Open items

- Whether `research_data_api` should show coverage on `cut_availability` for review before
  adoption.
- Minute-grain folds: the label limit uses instant keys; no settlement-tail fixture exists yet.
- A label horizon that reaches past the calendar's last session falls back to calendar days and
  may refuse a bound a full calendar would admit; that is the fail-closed direction.
