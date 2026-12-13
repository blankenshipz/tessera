# ADR 0287: The guardian's billable-frame fence follows control's settlement

## Status

Accepted. Narrows [ADR 0041](0041-execution-frames.md) section 7.2 (the open-frame fence) and
builds on [ADR 0205](0205-salad-precreate-auto-release.md) (never-ready release) and
[ADR 0228](0228-guardian-read-budget-settled-cleanup.md) (shared list reads, settled-group
cleanup). The guardian's `fence_refusals` table gains a `blockers` column, added in place like
its earlier columns. Control's schema is unchanged, so there is no migration. No spend cap,
`max_open_billable_frames`, `LOST_CREATE_MARGIN_SECONDS` or late-group watch changes.

## Context

The guardian counts a frame as open, and refuses the next reserve at `max_open_billable_frames`,
until its own records show it `stopped` or `reconciled`. Control can settle an attempt (proven
unclaimed at zero, a human reconcile, a guardian-bounded settlement) well before the guardian
closes that attempt's frame on its own clocks. Frames that bill nothing therefore hold slots:
in one run, four open frames with no route running refused new attempts at a limit of four until
the limit was raised. A fence refusal recorded only the count, so the blocking frames could not
be named without a session on the host. Separately, a busy or locked `service.db` raised out of
the loop outside a frame and stopped the guardian.

## Decision

1. **Two admin requests, both requests and never evidence.** Like `cancel` and
   `create_rejected`, neither waits for loop or verifier readiness, and both fence at once
   (stop-only recovery, inputs dropped, writers closed).
   - `release_unclaimed` (`proof` exactly `{"proof": "no_create_or_start_claim", "reason":
     "reconcile_unclaimed" | "auto_unclaimed_close"}`): a frame that was ever bound, allocated,
     begun, run, given output, allocation-uncertain or resolved, or whose fast release was
     voided, is fenced and refused (`release_unclaimed_not_applicable`) and stays open.
     Otherwise the request is recorded as a create rejection with source `control_unclaimed`.
     A frame never admitted `ready` cannot have sent a create (`ready` is refused once recovery
     is set), so it is released at once on the guardian's own exact-name 404 and complete
     project-list read, as `create_rejected_absent`. A frame admitted `ready` may have sent a
     create, so control's proof gives it no fast release: it stays open and counted until route
     deadline + `LOST_CREATE_MARGIN_SECONDS`, when the ordinary lost-create reads decide.
   - `close_frame` (bound frames only, else `close_frame_not_applicable`): fences, stops and
     ticks the guardian; an allocation-uncertain frame closes only on the provider's own exact
     stopped read (`_close_uncertain_stopped`). A group not read as stopped leaves the frame open.
   - Each refused release is noted once per reason in the frame record (`release_refused`), also
     from the loop's own lost-create resolve.
2. **Control's sweep.** The Salad provider sweep (so also after a restart) asks for the frame of
   each attempt in phase `unclaimed` (`release_unclaimed`) or `settled` (`close_frame`), after
   reading control's own guardian record (a closed verdict is receipted `already_closed` with no
   request). Newest first, at most 20 per tick within 20 s of guardian calls; a closed refusal
   code that cannot change is final and never asked again; other outcomes back off
   exponentially up to 8 tries. Every ask is receipted
   (`salad.guardian_frame_release_recorded`: frame, attempt, route, request, outcome, code,
   tries). Receipts are read incrementally by event cursor; candidates are read in keyset pages,
   so old refused attempts cannot starve a newly settled one. A failed sweep releases nothing.
   With several guardians (ADR 0280) a request goes only to the one guardian that holds the
   reservation. The manual unclaimed reconcile receipt names its frames (`guardian_frames`).
3. **Fence refusals name their blockers.** Each refused reserve records up to 8 blocking frames
   (frame, owning attempt, status, closed reason such as `unclaimed_waiting_margin`,
   `lost_create_waiting_margin`, `watch_needs_operator` or the bound frame's guardian reason),
   taken from the same rows the refusal counted. Names only.
4. **A locked database does not stop the guardian.** A busy or locked `service.db` in a pass is
   journaled (`guardian_db_busy`, class name only), the loop reads unready so admission stays
   closed, and the next pass retries with backoff; 20 busy passes in a row exit 1
   (`RUNTIME_FAILURE`, through `main`'s generic handler). A lock inside
   a frame still fails that frame closed exactly as before (`_loop_frame_failed`). Startup
   retries only a busy or locked database and closes the connections of each failed attempt.
   The busy timeout is explicit (`busy_timeout_seconds`, default 5 s).

## Consequences

- A settled attempt whose frame never admitted `ready` frees its slot on the next sweep instead
  of after the silence bound and settle window; a bound frame that reads stopped frees it at
  once. A frame that may still back a billable container keeps its slot: ready-admitted
  never-bound frames wait for the margin and bound frames need the provider's stopped read.
- On the first deploy every historical settled attempt is asked once (newest first, bounded per
  tick); most answer `already_closed` from the record read.
- Not covered: the exact class of the open frames seen in the run above was not recorded; the
  blocker names now make the next refusal diagnosable. A ready-admitted frame whose create was
  never sent still waits for the deadline margin.
