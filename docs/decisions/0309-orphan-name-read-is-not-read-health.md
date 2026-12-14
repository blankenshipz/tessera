# ADR 0309: A never-bound frame's name read is not provider read-health

## Status

Accepted. Amends ADR 0298. Guardian only; no schema change, no migration, no spec, plan or
contract digest change. Needs a guardian restart (the read record is per process and the frame
is persisted, so only the new code stops the false failures).

## Context

ADR 0298 gave the guardian a service-level record of its Salad reads (`provider_reads`), and the
executor defers a launch as `provider_unreadable` when a failure falls in the 120 s window and
either two or more reads failed in a row or the last exact read is older than 30 s.

When a Salad create is refused before the provider call (for example the use-time recheck answers
`Conflict`, recorded as `infra_salad_create_not_sent`), the guardian keeps the reserved frame in
recovery with no provider group bound. Each loop pass reads that frame's reserved name. With no
provider id the read is `read_group` by name, and a 404 comes back as `provider_unknown`, which
the bounded read retry treats as transient: three attempts per pass, each counted as a failed
provider read. Nothing counted a success: a recovering frame skips the rate read, and the
lost-create absence reads (`read_name`, `list_groups`) do not go through the bounded retry. So
one such frame, with no healthy frame beside it, deferred every launch for as long as it stayed
open: about 30 minutes until `needs_operator`, then intermittently until it closed as
`unconfirmed_deadline_held` at the route deadline plus 3600 s.

## Decision

1. **The reserved-name read of a never-bound recovering frame is not read-health.** The loop's
   exact-name read for such a frame calls the bounded read with `health=False`: it moves neither
   `consecutive_failures`/`failures_in_window` nor `last_success_at`. A "not found" there is the
   expected answer for a group that was never created, and a success there binds the frame, after
   which its reads are ordinary bound-frame reads.
2. **It is tried once per pass.** The same read is not retried inside the pass; the next pass (or
   the needs-operator backoff of ADR 0238) is the retry. No per-frame failure record
   (`provider_read_failed`) is written for it, before or after this change: `_record_read_failure`
   returns early for a row with no `provider_id`, so the frame's status is unchanged.
3. **Everything else is unchanged.** A bound frame's `read_instance`, the rate read, the reserve's
   fresh read and every other caller of the bounded read keep the default (`health=True`):
   they retry and count as before, and a failing one still makes the executor defer.

## Safety

The gate exists to stop launches during a Salad read outage. During a real outage a bound
frame's reads and the 5 s rate reads still fail and count, and the next reserve makes its own
fresh rate read and answers `rate_unreadable`, which ADR 0298 already turns into a wait. The only
signal dropped is a read whose failure cannot tell "outage" from "absent", and which was in
practice always "absent". With only such a frame open, an outage is seen by the next reserve
instead of by the gate: at worst one never-sent create, which ADR 0298 already handles as a wait.
No frame is released, closed or rebound by this change; the lost-create absence proof, its
clocks and the hold accounting are untouched.

## Early close: considered and not done

The request asked whether the guardian could close such a frame as soon as "not found" is
confirmed for a group it knows was never sent. It cannot, on its own records:

- The guardian learns "the create was refused before the provider call" only from the trusted
  server's report. The frame that triggered this had already answered "ready", which is the
  admission a create may follow. ADR 0205's never-ready path, the only "nothing was sent" fact
  the guardian records itself, does not apply, and it already has its own fast release
  (`NEVER_READY_SETTLE_SECONDS`).
- The create-rejected path (`CREATE_REJECTED_SETTLE_SECONDS`) shows the existing rule for a
  caller's claim: it shortens the wait but is never evidence, and release still needs the
  guardian's own exact-name 404 and a complete project list without the name.
- That list is what fails on a project with 100 or more groups (ADR 0238), so it is exactly the
  case that keeps such frames open. Closing on the 404 alone would trust a new claim against a
  read that cannot tell a missing project, and would ignore Salad materialising a create the
  client had already abandoned, which `LOST_CREATE_MARGIN_SECONDS` exists to cover.

Closing early could therefore strand a real group or real spend, so the frame keeps its existing
course (`needs_operator` after `LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS`, operator attestation, or
`unconfirmed_deadline_held` past `UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS`). With this ADR it no
longer blocks other launches while it waits.

## Not done (follow-ups)

- A positive, guardian-recorded "create not dispatched" fact (for example the trusted server
  answering a use-time recheck refusal through an authenticated guardian call that also ends the
  frame's "ready" admission) would allow a settle-time release like the create-rejected path.
  It needs a contract change and its own review.
- The absence reads (`read_name`, `list_groups`) still do not count as successes; an idle
  guardian with only such frames reports no recent success, which the gate treats as idle.
