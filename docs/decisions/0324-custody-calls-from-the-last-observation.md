# ADR 0324: Custody calls answered from the guardian's last observation

## Status

Accepted (guardian part), **shipped off**: `custody_observation_max_age_seconds` defaults to 0 and
a config that does not name it builds exactly the previous service. Turning it on (intended
value 15) is a separate reviewed change. No schema, migration, reply shape or digest change.
Takes effect when the guardian (the Salad safety service) is restarted; control, the executor and the runtime image are unchanged and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only; the setting is restart-only, not a hot tunable. Observations are
  memory only and are empty after a restart, so the first custody calls read the provider.
- **Mixed versions.** Refusal codes, the 401/503 mapping and every reply shape are unchanged, so
  the deployed runtime image and the executor need no change.
- **Rollback.** Set the value back to 0, or remove the key, and restart the guardian. Remove
  the key before starting a guardian that predates the setting.

## Context

Every input piece, output plan and output chunk made its own fresh provider read (two Salad
GETs). A frame staging many input pieces or uploading many chunks multiplied the guardian's
request rate on the shared key while the loop was already reading the same group every poll.

## Decision

- New restart-only setting `custody_observation_max_age_seconds`: number, 0 to 30
  (`MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS`, asserted not above
  `WORKLOAD_HEARTBEAT_FRESH_SECONDS`), refusal `invalid_custody_observation_max_age`, default
  **0 (off)**. It is passed to the service only when the config names it, so a config without
  it builds exactly today's service. Turning it on (intended value 15) is a separate one-line
  change after review; setting it back to 0 is the rollback. It is not a hot tunable.
- The service keeps `_observations`, memory only, written in one place: `_provider`, after a
  provider read completed (loop, custody fresh read, or any other caller), and only while the
  setting is above 0. A good entry is exactly one `running` instance on the row's bound
  allocation and machine, with no flagged or pending change; any other successful read is a
  bad entry. A failed read writes nothing.
- A custody call is answered without a provider read only when all hold: the setting is above
  0; the path is `/v1/workload/input`, `/v1/workload/outputs` or `/v1/workload/output-chunk`;
  every existing pre-check passed (binding, no recovery, before the stop deadline, a provider
  id, loop fresh at acceptance, guardian `armed` and not the acknowledging branch, not
  allocation-uncertain); the call was charged (token verified for the bound group and machine,
  after begin-once); no `allocation_pending`; not `budget_fenced` or `rate_unknown`; a good
  entry whose group, allocation and machine equal the row's; its age within the setting on
  both the monotonic and the wall clock (`0 <= age <= max`); the control heartbeat fresh and
  the stop deadline not passed. The call then runs the unchanged identity checks against the
  bound identity, without a provider read.
- Always fresh: begin-once, the call that binds, the legacy single output, the failure
  report, any call while a change is pending. When a cached chunk makes the outputs complete,
  a fresh provider read and the identity checks run before `_outputs_complete`; a transient
  failure answers 503 (`custody_transient`) with the chunk stored and completion unrecorded;
  another identity, a stopped group or a pending change refuses (a pending change is failed
  closed as a write while unconfirmed, as on the fresh path).
- The `salad_calls` health block gains `custody` (per-minute `cached`, `fresh`, `fresh_final`
  call counts) only while the setting is above 0.

## Consequences

- A cached answer calls neither `_provider` nor `_note_provider_read`: it writes no
  allocation, machine, sighting, pending change or allocation-read event and moves no
  `last_unseen_at`, `first_running_at`, `seen_running_at`, guardian poll, heartbeat or
  read-health record. Accrual stays clock-driven and is started only by the loop's sighting or
  begin-once (always fresh), so billing is never under-counted and no cap moves.
- Residual risk: after a move or provider-side stop the loop has not yet read, the old
  container (still holding a token for the bound machine) can be served input pieces or store
  output chunks for at most the poll interval, capped by the setting. It cannot make outputs
  final without a fresh read.
- Unchanged: refusal codes and the 401/503 mapping, request budgets, ADR 0226 behaviour, every
  reply shape, `unseen_run_gap_seconds`.
- Entries are dropped when outputs complete and age out (older than 30 s on the monotonic
  clock) at the next write; a fenced, recovering or closed frame's entry is never used because
  the predicate checks those states on the row.
