# ADR 0304: A stale operator config holds the stage

## Status

Accepted (control part). No schema change, no migration, no spec, plan or contract digest
change. Amends [ADR 0081](0081-validated-provider-registration.md) (the launch-time freshness
check) and the credential guard of the credential health contract
([docs/credential-health.md](../credential-health.md)). Ports the hold from the earlier
stale-config hold branch, which was never merged, onto current main.

## Context

`tessera serve` fingerprints the operator files it read at start (providers, Salad profiles,
trust, and the executor config). Before this change a launch after any of them changed failed
the stage for good with `operator_config_stale`, before any step or reservation, and wrote no
log line. Editing a profile is part of every credential rotation, so an edit made before the
restart failed every stage that reached its launch in between, at no cost but with the work
lost; the operator saw no journal line saying which file was the cause. The credential guard had
the same shape: a stage reaching its first step between a rotation and the profile's
`credential_version` update failed for good with `credential_version_mismatch`.

## Decision

1. `operator_config_freshness.launch_check` returns a `LaunchProblem` with a `hold` flag. Any
   recorded file that changed, was removed, cannot be read, or whose own loader now refuses it
   holds the launch under `operator_config_stale`; a file its loader refuses is also named in
   `invalid`. A hold is still fail closed: nothing is placed on a selection the file no longer
   names. Only a differing executor profile copy while control's own files are fresh stays a
   refusal (`operator_profile_mismatch`); an unreadable executor profiles file holds.
   `launch_problem` keeps its code-only answer.
2. The Salad driver holds before scaffolding (no attempt, hold or reservation) and before the
   route is approved and started (the attempt waits in its phase, nothing sent, no attempt
   number used). The hold is recorded once per stage, config read and spell as
   `campaign.stage_waiting_operator_config_stale` (stage, reason, attempt, file names, invalid
   names). The `stage_waiting_` prefix lists it under the stage's `waiting` in status. It is
   checked again every pass and clears by itself, recorded once as
   `campaign.stage_operator_config_hold_cleared`, when the files match the config read again
   (the edit undone, the file readable again) or `tessera serve` restarts and records the
   fresh files. No stage fails with `operator_config_stale`.
3. The first time each stale state (config read plus the changed paths and their current
   digests) is seen, control logs one warning naming the changed paths. Never file contents.
4. A credential `version_mismatch` holds the stage before any step instead of failing it,
   recorded once per pinned and enrolled version pair as
   `campaign.stage_waiting_credential_version_mismatch` with the sanitized credential event
   fields. It goes on once the states match. `expired` and `revoked` still fail the stage as
   before, and submission and approval still refuse a blocking state with a 409.
5. Nothing is re-read or swapped in mid-process. Widths, destinations and every other value
   still change only at a restart; an allow-listed safe reload is a separate decision.

## Addendum: visibility and a time signal (review fixes)

A hold had no upper bound and only a log line and an event to show it. Now:

- The credential version hold is recorded once per (stage, pinned version, enrolled version,
  spell) and cleared with `campaign.stage_credential_hold_cleared` on the pass that finds the
  versions matching, like the operator config hold. Control logs one warning when such a hold is
  recorded, naming the campaign, stage and the two version labels; never a reference or secret.
- `campaign_operator_holds.open_holds` reads the open holds of a campaign (a non-terminal stage
  whose newest hold event has no later clearing event) with since when, the file names the hold
  recorded or the version labels. `GET /campaigns/{id}/stage-status` lists them per stage as
  `operator_holds`.
- `tessera status` reads the stage-status route for a running campaign with nothing in progress
  (one extra read) and shows "waiting on operator config (restart control to apply the changed
  file: NAME)" or "waiting on credential version (...)", with how long the stage has waited.
- The stuck scan reports a hold older than 30 minutes under `no_progress` (the findings code
  check is fixed) with `operator_hold` (the kind), `held_seconds` and `threshold_seconds` in
  evidence and its own suggested action. It is record-only: the acting step acts only on
  `attempt_outcome_unknown` and `stale_execution_lease`, so nothing is done automatically.
  The hold events join the scan's fingerprint event types.

## Safety

A hold sends nothing and reserves nothing, so the ADR 0047 reason for the check holds: no work
goes to a destination the file no longer names. A grant that expires during a long hold takes
the existing `grant_expired_before_route` path. A run already started is untouched.

## Tests

`tests/test_operator_config_stale_hold.py` (every stale case holds, an invalid file is named and
held, the log line once per state with the path only, hold then clear on undo, hold then resume
after a restart with a fresh fingerprint, a second spell, a hold before the route starts),
`tests/test_operator_config_freshness.py`, and
`tests/test_campaign_credential_admission.py` (a version mismatch holds and resumes; expired
still fails; the hold logs once, reads as open and clears), `tests/test_campaign_stuck.py`
(a hold past 30 minutes is a record-only finding and resolves on clearing) and
`tests/test_status_cli.py` (the waiting lines and the stuck finding words).

## Deploy

Control only. No guardian or executor change, no order constraint.
