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
