# ADR 0333: A frame whose group is recorded but not yet armed reads `bind_pending`

## Status

Accepted. Ships **on**. No control or guardian schema change, no migration, no setting. One
new closed `reason` token (`bind_pending`) on an existing `reserved` status.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only.
- **Mixed versions.** Control already accepts `status: reserved` from the guardian; it now
  sees it (with `reason: bind_pending` and the recorded `provider_id`) where it used to see
  the refusal `assignment_missing`.
- **Rollback.** Restart the previous guardian. Nothing stored needs undoing.

## Context

f-02 (smoke1218f): the guardian's own provider read writes `provider_id` onto the reservation
(`_provider`) before `bind` arms the guardian assignment (`guardian.arm`); bind re-reads the
rate and the group in between, and either can fail or be slow. From the moment `provider_id`
was set, every caller treated the frame as bound and asked `guardian.status`, which raised
`assignment_missing` with no assignment row: the status read, the readiness gate in front of
`heartbeat` / `ready` / `bind` / `input_ticket`, the open-frame count and the identity-in-use
check. The live check's first settle keepalive hit it and failed terminally
(`prestart_failure: group_unsettled`); a retried bind could not even reach its own arm.

## Decision

`_frame_branch` has a fourth value, `bind_pending`: `provider_id` set and no assignment row
(`SaladGuardian.assigned`, a non-raising query). Then:

- `status` answers `status: reserved`, `reason: bind_pending`, `quarantine: true`, plus the
  usual fields (including `provider_id`). Never `armed`, never final.
- `_frame_verdict` reads `reserved`, so the frame **counts as an open billable frame** and the
  same group cannot be bound to another frame (`provider_identity_in_use`).
- The blocker list names it `reserved` / `bind_pending`.
- The readiness gate lets **`bind`** through (it re-reads the group, refuses any other
  identity with `provider_identity_mismatch`, then arms) and accepts a **`heartbeat`** (written
  on the reservation, the loop's silence clock; the guardian's own beat starts when it arms).
  `ready`, `input_ticket` and `reserve` are refused `guardian_unready`: nothing that admits an
  effect or delivers input runs before the guardian is armed.
- `import` and `import_chunk` are refused `guardian_unready` as well (not
  `assignment_missing`): nothing is sealed or served before the guardian's terminal readback.
- `close_frame` fences the frame like `cancel` (first cause `control_cancel`, stop-only
  recovery, writers closed, inputs dropped) and answers its `reserved` / `bind_pending` status,
  instead of raising `assignment_missing` before it fences. There is no guardian to tick yet;
  the next loop pass arms the frame stop-only and stops the exact group, and a later
  `close_frame` takes the bound path.
- A workload call (for example begin-once) on the frame stays a definite 401: no workload
  call is served before the guardian is armed.

Invariant: the stop, budget and lost-create paths are unchanged. They key on `provider_id`
and the reservation row, not on the branch: the next loop pass arms a recorded group (stop-only
under recovery, then the exact stop), `cancel` sets recovery at once, accrual, the deadline and
the heartbeat-silence clock run on the reservation, and the lost-create (never-bound) handling
still requires `provider_id` to be empty, so a `bind_pending` frame is never released as absent.

## Tests

`tests/test_guardian_bind_pending.py`: status, heartbeat, `ready`, `reserve`, `input_ticket`
(the readiness gate on a frame with an input store), a retried bind, another group's bind, the
loop arming it, the open-frame count, a second frame binding the same group
(`provider_identity_in_use`), begin-once (401), `cancel` and `close_frame` (fenced, then stopped
by the loop), and `import` / `import_chunk` (`guardian_unready`).
