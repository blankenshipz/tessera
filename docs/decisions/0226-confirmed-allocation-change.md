# 0226 — An allocation change is acted on only once two reads confirm it

## Status

Accepted. Narrows when the Salad safety service flags a changed instance or machine identity.
It does not change what a confirmed change does (ADR 0179, ADR 0207, ADR 0212, ADR 0216,
ADR 0221). No schema migration: the safety service adds one reservation column at startup, as
it does for its other columns.

## Context

During one morning of degraded Salad provider reads, two stages on two different instances were
flagged `allocation_changed` five seconds apart while their runtime was fetching inputs. Each
flag put the frame in stop-only recovery with `allocation_uncertain` set and closed custody's
writers. The safety service then refused every remaining `/v1/workload/input` call, so both
runtimes failed `input_fetch` and exited 1. Every failing run that morning had
`allocation_uncertain` set and was cut off after 0 to 10 of its 29 input requests.

**What the code did.** Every workload call, every input request included, makes a fresh
provider read (`_provider`). The first read that listed one instance with a different instance
id or machine id flagged the frame at once.

**What it did not do.** A timed-out or failed read raises and flags nothing, and so does a read
that lacks the id fields (`malformed_response`). An empty instance list keeps the bound
identity.

So the first hypothesis, that a degraded read is taken for a move, is refuted by the code. (An
independent static read reached the same conclusion.) The tests below pin it as a regression.
What could flag was a single well-formed read showing different ids. That happens on a real
move, or when Salad returns a wrong or stale instance; one such read was enough. Nothing
recorded what that read returned, so the two cannot be told apart afterwards.

## Decision

1. **Confirmation.** On a custody-started frame, or one with no guardian rebind left, a fresh,
   successful read showing a different identity is a *pending* change. It is stored as
   `reservations.allocation_pending` and recorded as one `allocation_read` event and one
   `allocation_change` frame note (`unconfirmed`). The bound identity stays in force: the
   guardian sees no change, and every workload call is still verified against the bound
   machine with the workload's own Salad-signed token. A call from any other machine is refused
   as before.
2. **Confirmed.** A later successful read showing the same changed identity, at least
   `ALLOCATION_CONFIRM_GAP_SECONDS` (15 s, a later guardian poll, never a back-to-back read)
   after that candidate was first read, confirms it. Reads come from several callers (the
   guardian's poll, every workload call, bind, reconcile), so the confirmation state is kept on
   the reservation. The existing path then applies unchanged: allocation uncertain, stop-only
   recovery, writers closed, and the guardian stops with `allocation_changed`. The frame note
   records `confirmed_two_reads`. The Salad API sends no explicit reallocation signal, so no
   single read confirms a change.
3. **Reverted.** A read showing the bound identity again drops the candidate (frame note
   `reverting`). Only when the bound identity is read again at least one confirmation gap later,
   with no differing read in between, is the pending change cleared (frame note `reverted`).
   A revert that does not hold keeps the 60 s clock running.
4. **Unknown, with an end.** The 60 s clock (`ALLOCATION_CONFIRM_SECONDS`, the post-start read
   window) starts at the first unconfirmed sighting. Nothing restarts it while a change is
   pending: not a new candidate, not a revert that does not hold, and not a failed, empty or
   partial read (those never confirm or revert). The bound is checked at the start of every
   provider read the service makes, the guardian's polls and every workload call included.
   When it has passed, the existing fail-closed path applies with the basis
   `allocation_read_degraded`.
5. **A failed-closed change stays failed closed.** Once a change is flagged (confirmed,
   degraded, or by a write as in item 6), its identity and basis are kept on the reservation.
   No later read undoes it, including one showing the bound identity again. The service keeps
   reporting the changed identity to the guardian, so the guardian stops with
   `allocation_changed`, and the reallocated-run retry rule matches.
6. **Calls while unconfirmed.**
   - **Input reads are served.** A read-only `/v1/workload/input` call is never refused on
     this basis alone, and neither is the workload's own failure report. Every other refusal
     still applies: the token, the bound machine, the instance state (the read must still show
     the instance `running`), the heartbeat, the stop deadline and recovery.
   - **A write fails the change closed.** A begin-once or output write does not wait. The
     workload runtime treats a refused write as final, so a lone refusal on a frame that looks
     healthy would turn a stray read into a permanent failure. Instead the write fails the
     pending change closed and is refused (basis `write_while_unconfirmed`). The frame then
     stops as a moved one (`allocation_changed`) and is retried as a reallocation.
     - The token is checked first, against the bound machine and the bound group, without a
       provider read. Only a token that passes fails the change closed; a token for another
       machine is refused and flags nothing.
     - The check runs before the write's own provider read, so the change is failed closed even
       when that read errors or comes back empty.
     - The only refusals that come earlier are the ones that never depend on a pending change:
       the frame not armed, already uncertain or in recovery, a binding mismatch, and for the
       chunked output routes (`/v1/workload/outputs`, `/v1/workload/output-chunk`) a request
       before begin-once or one past the output request budget. The legacy single-output route
       (`/v1/workload/output`) checks begin-once only after this step, so with a change pending
       an early legacy output request fails the change closed first. Either order fails closed.
   - **Writers stay open.** Closing custody's writers cannot be undone, so it waits until the
     change is flagged.
7. **What each read returned.** This is recorded at both set sites, with the same digests
   (12 hex characters of SHA-256 over the instance id and over the machine id, never the raw
   ids), so the two records of one read can be matched.
   - **Guardian site.** When the guardian decides `allocation_changed`, it records one
     `allocation_change_detail:` event. The event carries the bound and read identities as
     instance and machine digests, the read's state, its instance and machine counts, and the
     service's basis: `confirmed_two_reads`, `allocation_read_degraded` or
     `write_while_unconfirmed`. The reason itself stays `allocation_changed`, so control's
     classification, ADR 0221 and the reallocated-run retry rule still match.
   - **Service site.** The differing read, and every read made while a change is pending, is
     recorded as an `allocation_read` event. The event names the instance state, version and
     count, and one of these results:
     - `differs`, with the instance and machine digests;
     - `bound`;
     - `empty`;
     - `error`, with the error class.
8. **Unchanged.**
   - The pre-custody re-schedule (rebind) path.
   - The guardian's own comparison: it is fed the bound identity until a change is flagged.
   - The stop cause of a flagged change (`allocation_changed`), so control's classification
     and settlement are unchanged.

## Consequences

- One stray read no longer ends a run mid input fetch.
- **Spend bound.** A real move is acted on at most one confirming poll later, about 15 s. It
  is never later than 60 s after the first sighting, whatever the reads show meanwhile. The
  replacement instance may bill for that long before the stop. Every cap, the deadline and the
  guardian's own stops keep running throughout.
- During that window the old machine may keep serving its own Salad-signed calls. A different
  machine never can: its token does not match the bound machine.
- A frame whose change stays unconfirmed is failed closed at its first provider read after 60 s
  from the first sighting. That read is normally within one 15 s guardian poll. The read
  degradation is named in the basis rather than hidden, and the stop is the same
  `allocation_changed` as for a move.
- If the moves were real, this changes no outcome; only the reallocated-run retry does.
