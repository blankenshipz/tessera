# ADR 0258: A route proposal walks route-state history before the writer lock

## Status

Accepted. No schema change, no migration. Narrows the control writer-lock work of
`RemoteExecutionStore.propose` in the same way as ADR 0249, ADR 0250 and ADR 0251. Every
proposal guard (task route limit, one route per operation, one Salad group per attempt), fence,
lease rule, custody rule and fail-closed budget check is unchanged.

## Context

Launching three Salad routes a few minutes apart produced six executor give-ups
(`control_write_gave_up`, all lock/busy): three heartbeats and three lease renewals. Each
recovered and no lease was lost, but the stop rule (three give-ups in ten minutes) tripped. The
slow `command_write` lines (about 50 s and 49 s, and 31 s on an earlier day) lined up with the
launches.

Each Salad launch is preceded by the route proposal. Inside its `BEGIN IMMEDIATE` it read
`remote_execution.state` events three times:

- the task's route count (`resource_revision=1`, at most 32 routes per task);
- "this operation already has a route" (`json_extract` of `$.proposal.operation_id`);
- the Salad hook's "this group is already reserved" guard (`json_extract` of the
  organization, project and group, across every org).

Every route save appends the whole route state as a new event, so this event type is the bulk
of a large control database. On a new proposal nothing matches, so the two `json_extract` reads
had no early exit and parsed every route state while the proposal held the writer lock. The
executor's heartbeat and renewal writes wait at most 2 s per attempt inside a 12 s budget
(ADR 0248), so they gave up behind it.

The mechanism is reasoned from the code and measured on synthetic databases (SQLite VM steps,
not seconds); the live database was not read.

## Decision

1. **Walk before the lock.** `route_propose_checks.scan_before_propose` reads all three checks
   over the committed log before `BEGIN IMMEDIATE`, newest cursor first, in windows of 1000
   cursors. Each window is its own autocommit statement, so neither the write lock nor a long
   read lock (which in rollback-journal mode keeps every writer from committing) is held across
   the walk. The task and operation checks start at floors: a task's route needs its
   `task.created` event, an operation's route needs its `execution.package_prepared` event; a
   missing floor event means floor 0 (the whole log). The cross-org group guard has no floor.
   The scan records its watermark (the highest cursor it saw).
2. **Inside the lock, only newer events.** `propose_counts` and the Salad hook's
   `group_reserved` read only events above the watermark and add them to the scan's results.
   Events are append-only and cursors grow with commit order, so the sum equals the old single
   read. A scan for another org, task or operation, a missing scan, or any failure of the scan
   falls back to the old whole-log read inside the lock (slow, never wrong). A counted event
   deleted between scan and lock can only over-count, which refuses, never admits.
3. **Authority stays in the transaction.** The scan is only a head start: principal, task,
   operation, plan digest and admission are still checked inside the transaction for the
   authenticated org, task and operation, and a route committed between scan and lock still
   refuses the proposal.
4. **Name the holder.** `Store._mutate` also logs `command_write_held`, timed from the moment
   the write owns the lock, beside `command_write` (which includes the wait), so a slow line
   tells a holder from a waiter. The provider-input ticket write and pull read log their times
   the same way (`provider_input_ticket_write`, `_held`, `provider_input_pull_read`). Lines
   carry the label and the time only: no SQL, rows or secrets.

`RouteHooks.on_propose` gains a keyword `reserved_through=(watermark, reserved)`;
`RouteHooks.group_reserved` defaults to "no guard". The Salad hook keeps its exact old query
when no scan is passed.

## Relation to the journal-mode change

The separate change to the control database journal mode (WAL, still under review) is the same
contention class: one long writer stalls everyone in rollback-journal mode. The two are
complementary. This change removes the long hold at its source and works in today's journal
mode; WAL would let readers and the one writer overlap but would not shorten a long writer.
This change can ship on its own.

## Consequences

- In-lock proposal work no longer grows with route-state history
  (`tests/test_route_propose_short_lock.py`: the old reads add more than 8000 VM steps under
  the lock for 8000 extra events, the new ones under 200; two launch proposals with and without
  6000 other route saves do nearly the same work under the lock).
- The walk still happens, outside the lock, as short reads. A rare proposal whose scan fails
  takes the old path.
- Deploy only in a drain window (no live campaign, no held lease), like any control upgrade.

## Not done

- Other event-log reads under the writer lock elsewhere in the launch path were not audited
  beyond the proposal and the provider-input ticket; the new `command_write_held` line is meant
  to name any remaining holder on the next live launch.
- An indexed lookup for `$.proposal.operation_id` (as ADR 0252 did for the route id) would make
  the scan itself a seek; that needs a migration and is left as a follow-up.
