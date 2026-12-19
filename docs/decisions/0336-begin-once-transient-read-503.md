# ADR 0336: Begin-once answers 503 on the guardian's own transient read trouble or a stale heartbeat

## Status

Accepted. Ships **on**. Amends [ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md)
(custody calls answered 503 on the guardian's read failures) for `/v1/workload/begin-once`.
No control or guardian schema change, no migration, no setting, no reply-body change.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. The shipped runtime already retries a 503 begin-once with the
  same idempotency key inside its 90 s budget.
- **Rollback.** Restart the previous guardian. Nothing stored needs undoing.

## Context

f-06 (smoke1218f) exited `failed / custody / step claim` with `custody_work_begun: true` and
`guardian_last_workload_refusal: workload_rejected`, during a Salad API slow patch (provider
and rate read retries, a `read_group` timeout). Begin-once always makes a fresh provider read
and a fresh, strict rate read on the guardian's single thread under the 10 s request alarm.
Any failure there was answered 401, which the runtime treats as definite; a strict rate-read
failure also fenced the frame. A lost or cut reply after `begun=1` was committed, followed by
a keyed replay refused the same way, ends the run although begin-once is idempotent by key.

## Decision

1. A begin-once refused by its fresh provider read is marked `custody_transient` (503) by
   `_begin_once_transient` only when **all** hold:
   - the failure is transient: `is_transient_read_failure` (a timeout, including the request
     alarm firing during the read, or a non-deterministic `provider_unknown`);
   - the frame, re-read after the failure, is the same unfenced frame: no recovery, no budget
     fence, the same `provider_id`, inside its stop deadline, a **bound machine**, no uncertain
     allocation; and its guardian assignment is still `armed`;
   - the token verifies (`SaladWorkloadJWT.verify`) for exactly that organization, project,
     group and bound machine.
   It is counted in `workload_read_failures`, like the input and output paths.
2. Begin-once's rate check uses the bound-frame stale-rate tolerance (ADR 0204/0332), as a
   heartbeat does: within 60 s of the last good observation a transient rate failure keeps the
   last rate and the call goes on; past it `_budget` fences the frame and raises a fresh
   `rate_unknown`, refused 401 exactly as before. A rate-read failure is therefore never
   answered 503; it is not counted in `workload_read_failures`.
3. A begin-once refused **only** because the platform's controller heartbeat is stale is
   answered 503 (`custody_transient`), as the input path is since v0.150.4 (ADR 0315
   amendment). This is judged strictly after the token verified for the bound machine, the
   binding matched and the stop deadline was checked, at the same point in `_bound_workload`.
   The heartbeat refusal age (30 s) is shorter than the heartbeat silence the guardian allows
   (60 s), so a healthy frame could get a definite 401 in that band (e-08 saw 26.6 s gaps).
   A 503 grants nothing: `begun` is not written, and the runtime's keyed retry (bounded at
   90 s) is granted only after a fresh heartbeat lets it through every check again. It is not
   counted in `input_heartbeat_refusals`, which stays input-only. A frame whose machine is not
   bound yet stays 401 on a stale heartbeat.

Safety invariant: every identity, JWT, scope, binding, non-matching instance, fenced frame,
recovery, deadline, unready or stale guardian loop (`accepted - loop_at > 2`, judged before any
token check), or second begin with another key (`operation_consumed`) refusal is unchanged and
stays 401. A frame whose machine is not bound
yet stays 401 on a read failure: the caller cannot be proven to be this frame's. Any doubt in
the check (including an exception) keeps 401. A keyed replay of a committed begin-once that
meets the same transient trouble is 503 and is granted once a read succeeds; it changes nothing.

## Tests

`tests/test_guardian_begin_once_transient.py`: provider read outage and timeout (503, then
granted), wrong machine or group, fenced frame, unbound machine, deterministic failure,
`operation_consumed` (401); a stale controller heartbeat (503, granted after a fresh beat); a
stale heartbeat with a wrong machine token, on a frame in recovery or past its stop deadline,
and a stale guardian loop (401); a rate-read outage past the window (fenced, 401).
