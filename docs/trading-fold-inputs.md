# Trading fold inputs: event-bounded cuts and the test-input tail

This guide explains how a trading fold gets honest test inputs when the data for its last test
days is only known after the fold's test end. The contract is in
[docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md](decisions/0348-event-bounded-cuts-and-test-input-tail.md);
core enforces it in `tessera_control.fold_input_tail` and `tessera_control.availability`, and the
trading module validates its plan value in `tessera_trading.fold_tail`.

## The problem: December versus June

A fold's declared test input must be available no later than the fold's test end: for day keys,
the next midnight UTC after the last test day. A dated-rows cut is available at its `as_of` and
holds exactly the rows known at or before `as_of`.

The daily-bar connector stamps a bar as known at 20:00 America/New_York on its day. That is
00:00 UTC the next day in daylight time and 01:00 UTC in standard time:

- **June fold** (last test day `2001-06-29`): the last bar is known at `2001-06-30T00:00:00Z`,
  exactly the test end. A cut at the test end holds it and is admitted.
- **December fold** (last test day `2001-12-31`): the last bar is known at
  `2002-01-01T01:00:00Z`, one hour after the test end. A cut at the test end is admitted but lacks
  the last bar; a cut late enough to hold it is refused `as_of_after_fold_test_end`.

Settlement widens the gap: volume, VWAP and transaction counts are stamped up to 28 days after
the day, and dividends and splits up to 90 days after. An honest cut at the test end lacks the
last month of settled volume and the last quarter of corporate events for test-window days.

The connector's stamps stay as they are. Instead, a cut can separate knowledge time (`as_of`)
from row dates (`event_bound`), and a plan can declare how long after the test end such a cut may
be taken.

## Requesting an event-bounded cut

An `as_of_cut` takes an optional `event_bound`: a UTC day `YYYY-MM-DD` or an instant
`YYYY-MM-DDTHH:MM:SSZ`. Rows whose event date is after the bound are excluded whatever `as_of`
is; `as_of` still bounds knowledge time. The bound may be later than `as_of`. A log export takes
no bound.

Through the API, `POST /data/cuts`:

```json
{
  "connector_id": "example-daily-bars",
  "kind": "as_of_cut",
  "as_of": "2002-01-20T00:00:00Z",
  "mode": "latest",
  "entities": ["SYM_A", "SYM_B"],
  "event_bound": "2002-01-08"
}
```

Through MCP, `tessera_data_propose_cut` with the same fields and an `idempotency_key`. Only the
instance owner executes a proposal. The executed cut's manifest records `event_bound` and
`row_date_coverage` (`first`, `last`, `rows`, and the same per source when the cut lists
sources), and the run result returns both. A cut without a bound is byte-identical to before.

## Declaring the tail in a plan

The tail is part of the purged walk-forward split policy, so it is fixed when the fold is locked.
The trading plan value is an object:

```json
"test_input_tail": {"days": 35, "horizon_sessions": 5}
```

- `days`: calendar days after the fold's test end an event-bounded test input may be available;
  a whole number from 1 to 120.
- `horizon_sessions`: must equal the plan's `label_horizon_sessions`; core reads the horizon from
  the plan through the module's `split_policy` hook, so a different value is refused at plan
  validation.

`tessera_trading.fold_tail.split_policy_entries` turns it into the split-policy record entry
`test_input_tail_days` (here `"35"`). Unset, it writes nothing, so a plan without a tail keeps its
policy partition, lock digest and plan digest. Adding a tail later changes the lock; that is the
intended cost.

The trading experiment format carries `test_input_tail` as an optional field, validated with
these rules; it is left out of the plan's dump when unset. The module's `split_policy` hook
reports `test_input_tail_days` only when the plan declares a tail, and a fold lock built for such
a plan records that value in its policy record. Core reads the plan's declared tail from the
`split_policy` hook and admits nothing unless the lock's recorded tail equals it; a lock alone
cannot grant a tail.

## The admission rule

A fold stage's declared test input may be available after the fold's test end only when all of
these hold:

1. it is a dated-rows `as_of_cut` whose verified manifest carries an `event_bound`;
2. it is available no later than the test end plus the declared tail days;
3. its `event_bound` is no later than the label limit: the `label_horizon`-th session after the
   last test day, read from the lock's embargo keys, with the plan's label horizon when the
   lock's is larger (calendar days when the lock lists too few day sessions, which is never
   later; the last test key itself for timestamp keys);
4. its `event_bound` is before the sealed window start;
5. its snapshot holds only `dated-rows.json` and `dated-rows.jsonl` (both its file rows and its
   manifest's entries, which list chunked files). Any other file has no event bound, so a cut
   carrying one is refused `test_input_snapshot_not_bare_cut`, with a detail naming the file. A
   snapshot whose file list cannot be read is refused `as_of_after_fold_test_end`.

## Building the cuts

Rather than typing each fold's `as_of` and `event_bound`, ask the builder
([ADR 0342](decisions/0342-public-fold-cut-builder.md)) to derive them from the module's locked
plan, the fold locks and the session calendar. `POST /data/fold-cuts/plan` (owner CLI
`tessera data plan-fold-cuts --request-json JSON`) is a dry run; `POST /data/fold-cuts`
(`tessera data propose-fold-cuts`, with an idempotency key) proposes every cut as an ordinary
`as_of_cut`, all or nothing. The owner then executes each proposal as usual. A synthetic body:

```json
{
  "connector_id": "example.daily_bars",
  "module_id": "example.module",
  "split_lock_ids": ["lock_fold_a", "lock_fold_b"],
  "sessions": ["2001-01-02", "2001-01-03", "..."],
  "sessions_pin": "sessions",
  "roles": ["train", "test", "sealed"],
  "sealed_as_of": "2003-02-01T00:00:00Z"
}
```

- `sessions` must hash, as compact JSON plus one newline (`["2001-01-02","2001-01-03"]\n`), to
  the plan's pinned input named `sessions_pin`; the delivered sessions file must be exactly
  those bytes.
- Each `test` cut uses the plan's tail as described above; each `train` cut stays capped at its
  training end. A December `train` cut therefore lacks the last bar: the read reports
  `last_key_covered: false` rather than moving the cap. Name `last_key_fields` to judge
  coverage per field, and set `require_last_key` to fail the read check when it is missing.
- The `sealed` cut holds only rows between the sealed start (`event_floor`) and the sealed end
  (`event_bound`). Build and export it while the plan is locked with a seal waiver, then
  re-lock with the snapshot pin (and `connectors`); the set's `plan_digest` does not change.
  After that re-lock the sealed-window rule (ADR 0345) refuses the `sealed` role and the
  sealed cut's export (`sealed_window_refused`), so keep to this order.
- `tessera data fold-cuts PLAN_DIGEST` reads the set back with each cut's status and checks.

## What stays refused

- Any test input available after the test end without an `event_bound`:
  `as_of_after_fold_test_end`, as before.
- An event-bounded input available after test end + tail, or whose bound passes the label limit:
  `as_of_after_fold_test_end`.
- A bound that reaches the sealed window: `as_of_after_sealed_window_start`.
- A cut declaring an `event_bound` whose snapshot holds any file besides `dated-rows.json` and
  `dated-rows.jsonl`: `test_input_snapshot_not_bare_cut` (the extra file has no event bound). A
  cut without an `event_bound` keeps `as_of_after_fold_test_end` whatever else it holds.
- A malformed tail or bound: refused closed with `as_of_after_fold_test_end`.
- A lock whose tail the plan does not declare (or declares differently): no tail. A tail above
  120 days: refused.
- Training inputs keep their training-end cap; aggregating and unbound stages keep theirs.
- A stage that declares test inputs still cannot feed a fold stage.
- A plan without a tail behaves exactly as before.

## Worked examples

All symbols and dates are synthetic placeholders. The fold's last test day is `2001-12-31`, its
label horizon is 5 sessions and the lock's embargo keys list the next sessions `2002-01-02`
through `2002-01-08`, so the label limit is the end of `2002-01-08`. The plan declares
`{"days": 35, "horizon_sessions": 5}`; the test end is `2002-01-01T00:00:00Z`, so the tail allows
availability up to `2002-02-05T00:00:00Z`.

| Test input | Result |
| --- | --- |
| `as_of` `2002-01-01T00:00:00Z`, no bound | admitted, but lacks the `2001-12-31` bar |
| `as_of` `2002-01-01T01:00:00Z`, no bound | refused `as_of_after_fold_test_end` |
| `as_of` `2002-01-20T00:00:00Z`, `event_bound` `2001-12-31` | admitted; holds the last bar and its settled volume |
| `as_of` `2002-01-20T00:00:00Z`, `event_bound` `2002-01-08` | admitted; rows up to the label limit |
| `as_of` `2002-01-20T00:00:00Z`, `event_bound` `2002-01-09` | refused `as_of_after_fold_test_end` (bound past the label limit) |
| `as_of` `2002-02-10T00:00:00Z`, `event_bound` `2001-12-31` | refused `as_of_after_fold_test_end` (past test end + 35 days) |
| same inputs, plan without a tail | every event-bounded row above refused `as_of_after_fold_test_end` |

The 35-day tail covers settled volume (28 days) but not the 90-day corporate-event lag: a split
for `SYM_A` effective on `2001-12-28` that is first known on `2002-03-28` is not in any admitted
cut of this fold. A plan that needs it declares a longer tail, up to 120 days.
