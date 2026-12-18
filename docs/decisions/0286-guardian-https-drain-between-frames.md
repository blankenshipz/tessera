# ADR 0286: The guardian serves pending HTTPS requests between frames of a pass

## Status

Accepted. Amends [ADR 0238](0238-guardian-pass-structure.md) for the HTTPS listener. No
schema change, no new endpoint, no configuration change. The unseen-run gap
(`UNSEEN_RUN_GAP_SECONDS`, 60 s) and every money bound it charges are unchanged.

## Context

The guardian runs on one thread. ADR 0238 made it answer unix IPC (heartbeat, ready, status)
between frames of a pass, but `serve()` still called `server.handle_request()` once per loop, so
only one HTTPS request was answered per pass. With several Salad routes open a pass takes
20-25 s, and the HTTPS channel carries the live check's admin exchange (10 s client timeout) and
every workload custody call (input and output chunks, `begin_once`, heartbeats,
`report_failed`). Requests queued behind each other timed out: live checks failed before start
(`prestart`, `ServiceUnavailable` / `TimeoutError` at the guardian exchange), and in-container
runtimes ended with a custody failure, after which the route was fenced. Each loss used one of
the user's resubmissions although the provider and the workload were healthy.

## Decision

- `drain_https()` answers every pending HTTPS request the pass budget admits, on the loop
  thread, between frames (through the existing `ipc_drain` hook, after pending unix IPC) and
  after the pass. Only the first readiness check after a pass may wait (the old 0.2 s idle
  pacing); every other check is non-blocking, so an idle listener costs no loop time.
- Each request keeps the server's own handling: TLS, authentication, the stale-heartbeat
  refusal of workload calls (`WORKLOAD_HEARTBEAT_FRESH_SECONDS`), every refusal path and the
  request alarm from accept. The TLS handshake now runs inside the header bound
  (`HEADER_READ_SECONDS`), so a client trickling handshake bytes cannot hold the loop.
- Budget: the first HTTPS request of a pass is always served (the old slot, at most
  `CHUNK_REQUEST_SECONDS`). A further one is charged to the pass's IPC time and call count
  (`IPC_PASS_CALL_LIMIT`) and starts only while that time plus the slot's is under
  `HTTPS_PASS_DRAIN_SECONDS` (= `IPC_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS`), less one
  unix call while the pass's guaranteed unix call is still unused. A pass's IPC time therefore
  stays within `HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS`, the same IPC share ADR 0238
  already asserted, and `HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS +
  LOOP_PASS_ALLOWANCE_SECONDS <= UNSEEN_RUN_GAP_SECONDS` is asserted at import.
- Unix calls are drained first at every point, so heartbeats and ready are not starved by HTTPS.
- The listening socket is non-blocking. A connection reported ready that is gone by accept
  (reset or aborted in between) cannot hold the loop thread in `accept`. `EAGAIN`, `EINTR`
  and `ECONNABORTED` there count as no request and end that drain. Accepted connections stay
  blocking, with their own per-recv timeout and the request alarm.
- A server or service without the drain hooks keeps one `handle_request()` per pass.

## Consequences

Several custody calls and the live-check admin exchange are answered within one pass instead of
one per pass. A flood of slow HTTPS requests is cut by the pass budget and the call cap and waits
for the next pass, as unix IPC already did.

## Amendment (Unreleased, 2026-12-18): HTTPS time can no longer close the unix door

The shared budget starved heartbeats. With two or more containers pulling inputs, the listener
was never empty, so each drain ran to `HTTPS_PASS_DRAIN_SECONDS` (28 s). Every HTTPS request
was charged to the same pass IPC time that admits unix calls. Past `IPC_PASS_DRAIN_SECONDS`
(16 s), no heartbeat was answered for the rest of the pass, so control's beat aged past the 30 s
workload refusal. The "unix calls are drained first" bullet above did not prevent this: it held
only at the start of each drain.

- **Unix between HTTPS requests.** `drain_https()` takes the unix drain (`unix`) and runs it
  after every HTTPS request it serves, between frames and after the pass. A pending heartbeat
  therefore waits at most one HTTPS request, not a whole drain.
- **Split budget, same bound.** The first unix call of a pass is still always served. A further
  one starts while either of these holds:
  - The pass's unix time is under `UNIX_PASS_DRAIN_SECONDS` (4 s). This is a guarantee judged
    on unix time only, so HTTPS cannot spend it.
  - The pass's charged time on both channels is under `IPC_PASS_DRAIN_SECONDS`. This is the old
    shared rule, so with no HTTPS traffic unix keeps its old room.

  While the guarantee is open, a further HTTPS request starts only while the pass's HTTPS time,
  slot included, is under `HTTPS_OWN_DRAIN_SECONDS` (= 28 - 4 - 12 = 12 s). This keeps the
  guarantee and one unix call reserved. Once the guarantee is spent, the request starts while the
  whole IPC time is under `HTTPS_PASS_DRAIN_SECONDS`. Each channel has its own
  `IPC_PASS_CALL_LIMIT`. Whichever call starts last, a pass's IPC time stays within
  `HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS` (48 s), the bound asserted above. The proof
  is in the comment at `HTTPS_PASS_DRAIN_SECONDS`. The unseen-run gap and every money bound it
  charges are unchanged.
- **Cost.** Under a flood, HTTPS gets 12 s a pass, its first request included, instead of up to 28 s. Passes
  get correspondingly shorter, so this lowers per-pass throughput, not overall throughput.
- A rare stretch past the refusal age is still possible, for example a slow provider read on
  every heartbeat. It now costs the runtime a transient retry, not the pull
  ([ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) amendment of the
  same date).
- **Idle cost of settled never-bound frames (same change).** A lost-create-closed frame is no
  longer re-walked on every pass:
  - `close_writers` runs once per process, because a closed scope never reopens.
  - The frame is visited only when its late-group watch read is due, and never again once the
    watch has ended.
  - `_committed` neither accounts such a frame (it never ran, so accounting would only rewrite
    `accounted_at`) nor re-reads its row. It caches the frame's term: its frozen accrual, or
    `max(accrued, hold)` while the watch holds the cap. The cache expires at `resolved_at +
    LOST_CREATE_WATCH_SECONDS`, and never for a hold floor (`zero_cost_refused` /
    `settle_floor`), so with `total_cap_cents` set an idle pass makes no row read and no
    reservation write for these frames, including during the 24 h watch.

  Each skip lasts only while the row still carries the exact unbound resolution it was judged
  on, and an admin call on the frame ends it. The pass metric `open_frames` still counts a
  skipped needs-operator frame.
