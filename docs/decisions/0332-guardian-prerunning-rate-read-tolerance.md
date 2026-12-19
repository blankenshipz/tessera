# ADR 0332: A bound frame tolerates a brief rate-read outage before it first runs

## Status

Accepted. Ships **on**. Amends [ADR 0204](0204-guardian-transient-read-tolerance.md)'s
pre-start rule. No control or guardian schema change, no migration, no setting, no reply-shape
change.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only.
- **Mixed versions.** Control sees fewer `rate_unknown` refusals and nothing new.
- **Rollback.** Restart the previous guardian. Nothing stored needs undoing.

## Context

e-03 (smoke1218e) was fenced with `rate_unknown` while its group was `deploying`: a 2.69 GB
image pull took about 6 minutes, and every heartbeat and loop pass re-reads the published
rate. ADR 0204 kept the last good rate for `RATE_STALE_WINDOW_SECONDS` (60 s) only once the
instance had been seen running (`first_running_at`). Before that, one transient read failure
fenced the frame, although Salad bills nothing while an instance is not running.

## Decision

`_stale_rate_tolerated` no longer requires `first_running_at`. The tolerance applies to any
**bound** frame (`provider_id` recorded), running or not, under exactly the ADR 0204 bound.

Money-safety invariant (unchanged in kind, now also before running):

- Only a failure the read marks `transient_read` (timeout, non-deterministic
  `provider_unknown`) is tolerated. A stale or mismatched observation, a credential refusal or
  any other error still fences at once.
- The last **good** observation must exist (`rate`, `rate_at`), not be marked `rate_unknown`,
  and be under `RATE_STALE_WINDOW_SECONDS` old. A tolerated read never moves `rate_at`, so at
  most 60 s pass on a stale rate, whatever the number of failed reads.
- A budget-fenced frame and an unbound reservation (no `provider_id`) fail closed as before.
- Accrual and the per-run cap check continue at the last known rate; a price change seen
  after the outage fences; the route deadline still stops.
- `ready` (the create/start admission) stays strict: it is never tolerated.

Before an instance runs the exposure is lower than in the running case ADR 0204 already
accepts, so this widens nothing that bills.

## Tests

`tests/test_guardian_prerunning_rate_tolerance.py` (one blip, the window then the fence, a
deterministic failure, no good rate, an unbound reservation, `ready` strict before running, a
budget fence failing closed, a price change after the outage fencing); the old pre-start test in
`tests/test_guardian_transient_read_tolerance.py` now asserts the window, then the fence.
