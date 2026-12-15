# ADR 0320: Count the guardian's own Salad requests

## Status

Accepted (guardian part). No schema, migration, contract, digest, setting or money change. Additive
keys only: `salad_calls` in the guardian health file and in the read-only `open_frames` capacity
answer. Takes effect when the guardian (the Salad safety service) is restarted; control, the executor and the runtime image are unchanged and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. The counter is memory only and starts empty at each start.
- **Mixed versions.** Control's health reader ignores unknown keys, so an older control reads a
  newer guardian's health file and capacity answer unchanged; a newer control with an older
  guardian simply sees no `salad_calls`.
- **Rollback.** Restart the previous guardian. Nothing is stored, so nothing is left behind.

## Context

The guardian's Salad request rate is estimated from code, not measured, and a 429 was
invisible: `_bounded_send` dropped the HTTP status and Retry-After when it raised
`ProviderUnknown`, so a 429 was recorded only as `non_2xx_4xx`. The kept-open connection, the request
limiter (ADR 0322) and the phase cadence (ADR 0323) need measured rates to tune and to verify.

## Decision

1. **Transport seam.** `SaladHTTPTransport.attach(*, observer=None, session=None, gate=None,
   request_seconds=None)` stores four optional hooks; `__init__` and `_credential_probe` set
   all four to `None`, which is today's behaviour. Only `observer` is used here;
   `session`, `gate` and `request_seconds` are stored for later changes. `_request` calls
   `observer(kind, outcome, seconds, flags)` once per attempted request from its `finally`,
   inside `try/except Exception`, so an observer can never change a result. `outcome` is one
   closed token (`2xx`, `404`, `429`, `4xx`, `5xx`, `3xx`, `timeout`, `connect`, `reset`,
   `malformed`, `local`); `flags` holds `html`, `reused`, `stale_retry` and `retry_after`
   (whole seconds or None).
2. **Named effect kinds.** `_classify_request` names `POST .../stop`, `POST .../start` and
   `DELETE` of the group as `stop`, `start` and `delete` (previously `other`).
3. **Counter.** `SaladCallStats` (memory only, one lock, daemon threads report too) keeps
   wall-minute buckets (current plus 5 complete), per kind counts by outcome and up to 512
   latency samples, per purpose counts, a sliding 60 s count, and since-start totals.
4. **Purpose.** The guardian labels each call with a closed purpose. Actions with one meaning
   take it from the action (`gpu_class` is `price`, `stop`, `delete`, `list_groups` is
   `list`, `read_events` is `events`, `read_logs` is `logs`); reads whose meaning depends on
   the caller take it from a per-thread `_calling(purpose)` block (`poll`, `poll_stopping`,
   `custody_fresh`, `bind`, `probe`, `close_check`, `delete`, `operator_read`); absence and
   name reads default to `absence`.
5. **Outputs.** The health file gains `salad_calls` (full block) beside `guardian_passes`,
   written at the existing interval. The `open_frames` answer gains a compact `salad_calls`
   (five integers, under 300 bytes). Control's health reader ignores unknown keys and is not
   changed.
6. **Status carried.** `ProviderUnknown` carries `http_status` and `retry_after_seconds`;
   its text stays `provider_unknown`.

## Consequences

- No request, result, retry, deadline, gap value or reply field an executor validates
  changes.
- **Deviation from the design.** The design let a failure record's `request_kind` gain
  `stop`, `start` and `delete`. That field is a closed `Literal` in `ProxyResult` and in the
  executor's `proxy_request_kind`, and the same transport serves the executor. Widening it
  would change the executor's validated vocabulary and stored records (a rollback hazard).
  So failure records keep `other` for these three; only the counter names them.
- The executor's own Salad requests are not counted; they are outside the guardian.
- `poll_stopping` labels the tick of a stop-only (recovery) frame and of a frame whose loop
  pass failed; an ordinary frame's tick is `poll`.
