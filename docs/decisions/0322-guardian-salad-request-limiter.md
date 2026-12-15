# ADR 0322: The guardian's Salad request limiter

## Status

Accepted (guardian part). Ships **on** with the default `salad_requests_per_minute` of 150. Builds
on the request counter of [ADR 0320](0320-guardian-salad-request-counter.md). No schema,
migration, reply shape or digest change. Takes effect when the guardian (the Salad safety service) is restarted; control, the executor and the runtime image are unchanged and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. `salad_requests_per_minute` is restart-only, not a hot tunable. The
  limiter is memory only: windows, a 429 penalty and the breaker start clean at each start.
- **Mixed versions.** The executor's use of the shared transport is not limited or counted, and
  no reply an executor validates changes.
- **Rollback.** Restart the previous guardian. Remove `salad_requests_per_minute` from the
  guardian config first if it was added: a guardian that predates the setting does not know the
  key.

## Context

The guardian, its daemon reads and the executor share one Salad key with a per-key request
budget. A 429 was invisible to the guardian, and nothing bounded its own request rate.

## Decision

- `salad_limiter.SaladLimiter` (memory only, thread-safe, injectable clock) counts every request
  the transport reports in a sliding 60 s window and a 10 s burst window (`limit // 4`). New
  restart-only setting `salad_requests_per_minute` (int, 60..220, default 150; refusal
  `invalid_salad_requests_per_minute`), in `GUARDIAN_CONFIG_OPTIONAL` and
  `validate_service_parameters`; not a tunable.
- Classes: P0 (`stop`, `poll_stopping`) always admitted, never delayed, also with an open
  breaker or a 429 penalty; P1 (`bind`, `custody_fresh`, `close_check`, `probe`, `price`, a
  promoted poll) below `L - 10`; P2 (`poll`) below `L - 30`; P3 (everything else) below `L - 50`.
- Inside a pass the limiter never sleeps and nothing is refused at send time; only a due poll
  can be skipped, decided before the tick. Outside a pass a P1 request waits at most 1 s, then
  raises `ProviderUnknown(reason="provider_unavailable", detail="rate_deferred")`, a transient
  read failure; its own retries right after a refusal do not wait again.
- A skipped poll is not a failed read and moves neither `next_poll` nor `last_poll`. A skip is
  allowed only for a frame the guardian is not stopping, while its last completed tick is
  younger than `POLL_MAX_DEFER_SECONDS` (20 s; 15 s before running) and
  `since + 2 * max(last_pass_gap, last_pass_seconds) + 10 <= missed_poll_seconds`; with no
  measured pace it is promoted. Asserted: `15 + POLL_MAX_DEFER_PRESTART_SECONDS <= 60 / 2`.
- 429: penalty of Retry-After (cap 60 s) or 2/4/8/16/30 s doubling with 50-100% jitter; P2/P3
  refused, P1 one per 2 s; effective limit halved (floor 60), +10 per clean minute.
- Breaker: opens on 5 consecutive failures (5xx, timeout, connect, reset) or >= half of >= 10
  within 30 s; P3 refused, P2 one probe at 5 s doubling to 30 s, P1 one per second; closes on
  2 consecutive answered requests. It extends no tolerance.
- The single-attempt start-events read is P1 (purpose `events`) and is never gated before its
  durable claim. Its own daemon thread waits up to `EVENTS_READ_WAIT_SECONDS` (20 s) for a P1
  slot; with none it sends nothing, counts a deferred P1 and records the closed outcome
  `unavailable` on the frame record. The start-failure evidence is read or recorded as
  unread, never silently lost.
- The floor of the setting is 60 (the 429 floor): P2 keeps 30 and P3 keeps 10 a minute, so
  neither class's room is ever zero.
- A stale kept connection's resend (ADR 0326) is two wire requests: the observer adds one more
  `note_send` when the report has `stale_retry` and the resend connected. The breaker sees
  only the final outcome.

## Consequences that are accepted

- **Outside a pass a P1 request can fail.** Bind, a fresh custody read, a strict price read and
  the close check wait at most 1 s, then fail as `rate_deferred`. On a workload custody call
  that is a 503 and one `workload_read_failures` count.
- **Retry-After is honoured only in part.** Price reads are P1 and are sent inside a pass
  regardless, and a deferred poll is promoted after 20 s (15 s before running). During a 60 s
  penalty the guardian still sends about 24 price reads a minute per price class plus about 6
  requests a minute per frame. P2 and P3 are refused for the whole penalty.
- **A deferred poll can end as `missed_poll`.** A poll deferred for 19 s followed by one
  worst-case pass (4 frames, about 108 s) reaches about 127 s, over the 120 s missed-poll
  default; without the deferral it is about 113 s. The result is a `missed_poll` stop, which
  is fail-closed and accepted.
- The limiter block's `penalty_until_monotonic` and `last_429_monotonic` are monotonic seconds
  of the limiter's own clock; the call counter's `last_429_at` beside them is wall time.

## Unchanged

`unseen_run_gap_seconds` (60 + 16(n-1)), `admission_gap_seconds`, `liveness_bounds`,
`EXTRA_FRAME_PASS_SECONDS`, `READ_DEADLINE_SECONDS`, `POSTSTART_READ_*`, `PRESTART_READ_*`, the
stop retry, the ADR 0298 `provider_reads` block, every executor-validated reply, and the
executor's use of the transport. Accrual runs by the clock until a stop is confirmed, so a
skipped poll can only charge more.

## Differences from the design

- Counting is done from the ADR 0320 observer (when the transport reports the request), not a
  transport gate before the send: the transport's `gate` hook is stored but not called yet. A
  later change may move `note_send` to the gate.
- All price reads are P1 (never skipped). The design's P2 loop price (skip the refresh) is
  not implemented; inside a pass a P1 read is sent anyway, so this only means fewer skips.
- P3 reads (absence, list, logs, operator reads, settled delete) are counted but not skipped: turning them into failed reads could drive fail-closed paths.
