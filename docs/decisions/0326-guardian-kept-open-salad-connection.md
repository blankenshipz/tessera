# ADR 0326: Kept-open Salad connection for the guardian loop thread's reads; pass shape of 5 requests

## Status

Accepted. Ships **on**: no setting. No schema, migration, reply shape or digest change. Request
deadlines, certificate checks, `unseen_run_gap_seconds`, holds and liveness bounds are unchanged.
No stop is sent later and no billing is counted later than before; an uncertain orphan's close
check can run one turn later, which only lengthens accrual. Takes effect when the guardian (the
Salad safety service) is restarted; control, the executor and the runtime image are unchanged
and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. The kept connection lives in the process: a restart starts with
  none and opens one on the first loop-thread GET. Nothing is stored.
- **Mixed versions.** Nothing outside the guardian sees the connection or the pass shape. The
  executor's transport attaches no session and behaves as before.
- **Rollback.** Restart the previous guardian. There is no stored state to undo.

## Context

Every guardian Salad request opened its own connection: DNS lookup, connect race and TLS
handshake inside the 2 s read deadline. The loop thread makes most of the guardian's Salad
requests. Some reads (post-stop events, exit watch, container log) run on daemon threads.

## Decision

- `salad_keepalive.ProviderSession` holds one kept-open `KeptHTTPSConnection` for the service.
  `serve` binds it to the loop thread before the first pass (`ProviderSession.bind`); without
  `serve` it is bound to the first thread that acquires it. Other threads get a fresh connection.
  It is replaced after 30 s idle, 600 s of age or 1000 requests, and a connection whose
  release never ran (still in flight) is never reused.
- `SaladHTTPTransport._request` uses it only for a GET, outside a preflight session, on the
  owning thread, and only when the transport was built with the production connection
  factory. Deadlines are unchanged: the request's total runs from its start and covers any
  reconnect. A reused connection that fails with a reset, broken pipe, remote disconnect, bad
  status line or a TLS end-of-stream (`ssl.SSLEOFError`, `ssl.SSLZeroReturnError`) is discarded and the GET resent once inside the same deadline. The
  connection is kept only after a clean exchange (whole body read within the limit, no
  `Connection: close`, not 429/5xx, not HTML); any exception discards it.
- POST and DELETE keep a fresh connection. A non-GET is never retried.
- The service creates the session, passes it through `attach` in `_bounded_send`, and
  discards it in `close` and `_close_partial`. The executor attaches no session.

- Pass-shape rules in `_loop_frame`: R1, the uncertain-orphan close check is skipped in a turn
  whose tick sent a stop and runs on a later turn that sends none. Stops retry every 30 s and a
  stopping frame is ticked every 2 to 5 s ([ADR 0323](0323-guardian-phase-cadence.md)), so the
  check is not starved while passes are shorter than the stop retry interval; a stop is never
  held back for it. R2, after the unbound recovering probe binds a
  group the frame returns with `next_poll` cleared and is ticked on the next pass. A turn now
  makes at most 5 requests, so `EXTRA_FRAME_PASS_REQUESTS = 5`; `EXTRA_FRAME_PASS_SECONDS`
  stays the pinned 16.0 with `5 x 2 s <= 16 s` asserted. `unseen_run_gap_seconds` is unchanged.
- `tests/test_guardian_pass_time_model.py` is the re-derivation harness for these figures.

## Consequences

Fewer handshakes per loop-thread read; deadlines, certificate checks and the executor's
transport behaviour are unchanged. Salad documents no keep-alive timeout, so the 30 s idle
bound is a guess; a wrong guess costs one resend inside the same deadline.

The close of an uncertain orphan needs a turn without a stop. If every pass were 30 s or more
apart, every turn of that frame would resend the stop and the check would not run: the frame
would stay an open orphan, accruing and fenced, until passes shorten or an operator reconciles
it. That errs toward counting more and stopping more, never less.

Related: [ADR 0320](0320-guardian-salad-request-counter.md),
[ADR 0321](0321-guardian-one-price-read-per-gpu-class.md),
[ADR 0322](0322-guardian-salad-request-limiter.md).
