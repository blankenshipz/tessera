# 0254 — Route and campaign concurrency limits are layered settings, not code constants

## Status

Accepted. Amends ADR 0061 (the campaign concurrency limit was lower-only) and ADR 0208 (control's
`salad_max_concurrent_routes` and the executor's `max_concurrent_paid_routes` were bounded 1 to 4
in code). ADR 0191's executor bound is amended the same way; its guardian bound is not. No schema
change and no migration: the campaign limit's table has no upper CHECK, and the audit fields are
added to an existing event's payload.

Amended by [ADR 0275](0275-salad-machine-size-and-route-width.md) (route width 1..64, guardian
frames 1..16): `ROUTE_WIDTH_HARD_CAP` is 64 and the guardian's frame limit is 16, so the bounds
of 16 routes and 4 frames below are historical.

## Context

The number 4 was a validation bound in four places: the executor's
`max_concurrent_paid_routes`, the executor's capacity report to control (control refused a
heartbeat that reported more), and control's `salad_max_concurrent_routes` in both readers of
the campaign-providers file. Nobody could run wider without a code change. A campaign's own
concurrency limit could only be lowered, so an agent that lowered it to look at one stage could
never undo that.

## Decision

1. **One installation hard cap; the operator's files are the ceiling.** The literal bounds are
   replaced by `route_width.ROUTE_WIDTH_HARD_CAP` (16). It only bounds what an operator file may
   say. 16 is twice the width an installation is expected to need once the control database runs
   with write-ahead logging, and it keeps one executor's per-pass work (one supervised child and
   one lease per route) bounded. It is far below the project hard cap (64). Defaults are
   unchanged (executor 1, control unset). The capacity report accepts the same cap, so a report
   is never refused for a width its executor's config accepts. The slot ledger's report reader
   uses it too.

   **Operator guidance.** Keep the widths at 4 while the control database uses SQLite's rollback
   journal. More concurrent routes than that jammed the control database under rollback
   journaling. Once write-ahead logging is live, about 6 to 8 is the intended next step.

   **Deploy order for widths above 4.** Upgrade control first. Control accepts reports from
   older executors, whose widths are at most 4. Then upgrade the executors, and only then raise
   the operator files. An executor reporting more than 4 to an older control has its heartbeat
   refused.

2. **The guardian's frame limit stays 4, and it is a chosen bound.** It was checked whether
   `MAX_OPEN_BILLABLE_FRAMES_LIMIT` could be derived from the timing budget. It cannot. The
   per-pass assertion holds for every frame count N: the admitted gap
   (`unseen_run_gap_seconds`) grows by exactly the extra pass time each further frame adds
   (8 provider reads × 2 s = 16 s). So the assertion does not limit N. What grows with N is the
   cost:
   - every run is charged, and may hide, 60 + 16 (N − 1) seconds of unseen billing per gap
     (108 s at 4);
   - the liveness clocks go up to twice that (`LIVENESS_BOUND_MAX_SECONDS`, 216 s at 4).

   Raising the limit means accepting a longer charged gap and slower stop clocks, or making each
   extra frame's pass reads cheaper. That needs its own ADR amending 0041, 0191 and 0238. The
   timing assertion is unchanged.

   One guardian is therefore the real per-guardian bound at 4. Each executor has a single
   `guardian_socket` and defers a start once its guardian's frames are occupied, so one
   executor's real width is min(`max_concurrent_paid_routes`, its guardian's frames), at most 4.
   A fleet wider than 4 needs more **executor + guardian pairs**, each pair at most 4. The
   startup width check (`startup_checks.width_finding`) sums the executors and the guardians,
   still enforces control ≤ executors ≤ guardians, and warns when one executor is set wider
   than `MAX_OPEN_BILLABLE_FRAMES_LIMIT`.

3. **The campaign limit can be raised or lowered.** `POST /campaigns/{id}/concurrency-limit`
   (`tessera_limit_campaign_concurrency`, `tessera campaign set-limit`) is revision-guarded and
   idempotent as before.
   - **Lowering** is open to anyone who may steer the campaign: the submitting agent or a
     person. Setting a first limit counts as lowering (from no limit).
   - **Raising** is a person's act. ADR 0281 narrowed this: an agent may only lower (or keep)
     a campaign's limit, and any raise by an agent is refused with `agent_cap_concurrency`
     (403), even of a limit the agent set itself. The rules below about the setter and a
     person's value describe the earlier design; they no longer let an agent raise. Earlier
     text: a limit an agent set could be raised by that agent (the only agent that may steer
     the campaign) or a person. The setter is read from the latest `campaign.concurrency_limited`
     event, from its new `actor_kind` field or else the recording principal's role. When no
     event is found, only a person may raise it (fail closed).
   - **An agent never raises above a person's value.** Lowering a person's limit does not make it
     the agent's to raise past it: an agent's raise is also capped by the `to` of the latest
     `campaign.concurrency_limited` event a person recorded (`actor_kind` `human`). If any
     person ever set a limit, an agent can raise back up to that person's most recent value and
     no further; a person may raise above it. A limit event whose setter cannot be resolved, or
     a person's value that cannot be read, refuses the agent's raise with 403 (fail closed).
   - **A raise is bounded** by the lowest of three layers: the project's `max_concurrency` (when
     configured), the operator's project ceiling (`TESSERA_MAX_PROJECT_CONCURRENCY`), and, when
     every stage can only run on Salad, control's `salad_max_concurrent_routes`. A raise above
     that is refused with HTTP 422 naming the binding layer. The same bound is checked on every
     set, a first limit and a lower included, so a stored limit never exceeds the binding layer.
     Equal to the current value is refused with 409.
   - **The event** `campaign.concurrency_limited` keeps `from`, `to` and `reason` and adds
     `actor_kind`, `direction` (`raise` or `lower`), `ceiling` and `ceiling_layer`.

   No layer an agent cannot set is widened by this. The project's limit stays human-set (ADR
   0171), the operator's ceiling and widths stay the operator's, and approval, the budget cap and
   the spec are unchanged.

4. **The layers, and where each is enforced on a Salad stage:**

   | Layer | Set in | Who sets it | Default | Bound | Enforced at |
   |---|---|---|---|---|---|
   | campaign `max_concurrent_stages` | campaign steering | lower: submitting agent or person; raise: person only (ADR 0281) | none | 1..64, raise ≤ binding layer | runner, before reservation (`_reservation_held_back`); a separate read, delays new reservations only |
   | project `max_concurrency` | `PUT /projects/{id}/execution-limits` | person | (required to grant) | 1..operator ceiling | grant issue, in the grant's write transaction (`execution.issue_execution_grant`); the runner's pre-check is advisory |
   | operator project ceiling | `TESSERA_MAX_PROJECT_CONCURRENCY` | operator | 8 | 1..64 | as the project limit (`ConcurrencyCeiling.admits`) |
   | control `salad_max_concurrent_routes` | campaign-providers file | operator | unset (unbounded) | 1..16 | runner, before grant (slot ledger `free_slots`); a separate read |
   | executor `max_concurrent_paid_routes` | executor config | operator | 1 | 1..16 | executor lease gate and route start, in process |
   | guardian `max_open_billable_frames` | guardian config | operator | 1 | 1..4 per guardian | guardian reserve fence, in its write transaction (authoritative) |

   The campaign layer counts stages with an unfinished or unknown attempt. The control width
   and the campaign limit are checked before the grant, outside its transaction. Two runner
   decisions in one tick could both pass them, and the project limit (transactional) and the
   guardian fence (transactional) backstop that race. This was already so before this change and
   is not changed here.

5. **One read-only view of every layer.** `GET /campaigns/{id}/concurrency-limits`
   (`tessera campaign limits`, MCP `tessera_campaign_concurrency_limits`, scope `campaign:read`)
   returns:
   - each layer's value and what it counts in flight;
   - who set the campaign limit;
   - the binding layer and the effective limit;
   - the highest value a raise may reach and the layer that sets it.

   For a campaign with Salad stages it adds the slot ledger's free slots and defer reason, as
   counts only. The Salad route layers bind the campaign only when every stage is Salad-only. It
   reads in autocommit, holds no snapshot across the view and never takes a write lock.

## Follow-ups

- The standing approval's `max_concurrent` stays 1 to 4. It is backed by a database CHECK
  (`campaign_standing.max_concurrent BETWEEN 1 AND 4`), so widening it needs a migration.
- Raising the guardian's frame limit needs the timing decision in section 2.
