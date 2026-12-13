# ADR 0296: Offline rehearsal of a campaign spec's Salad stages

## Status

Accepted. Additive: a new read-only, offline CLI action and module. No schema change, no
migration, no digest change, no configuration key. Nothing in the control service, executor or
guardian changes behaviour.

## Context

Each of the last three Salad smokes (2026-12-12) found a deterministic mismatch between two
layers of the platform, and each was found only by a live paid launch, then fixed by a deploy:

1. A3 ([ADR 0290](0290-salad-template-leaves-room-for-command.md)): submit admitted a 32-token
   adapted `argv_template`; the package refuses the 33-item task argv on every attempt.
2. A4 ([ADR 0291](0291-salad-live-check-charges-billed-time.md)): the guardian's reserve
   admitted a hold that the live check's create check refused, because it charged the unbilled
   provisioning allowance.
3. A5 ([ADR 0292](0292-salad-start-admission-bounds-the-backdate.md)): the guardian backdated
   accrual on a created, never-started group, and the live check's start check then charged
   the whole remaining deadline (`need 12 c, hold 10 c`) where the guardian's `ready` admitted.

All three are pure functions of the stage (template, workload seconds, hold), the published rate
and the guardian's frame count. None needs Salad, money or the live control database to show.

## Decision

`tessera campaign rehearse --spec FILE --rate USD_PER_H --frames N [--settle-seconds S] [--json]`
(module `campaign_rehearse`) runs, for every Salad candidate of an expanded campaign spec:

- **submit**: `parse_spec_json` + `normalize`, the same structural parse submit uses.
- **package**: the Salad provider's own submit check (`SaladRouteProvider.validate_stage`)
  against the package's own allowlist predicate (`runtime_packages.kubernetes_package_refusal`:
  at most `models.MAX_KUBERNETES_ARGV_ITEMS` items, each non-empty and at most 4096 UTF-8 bytes,
  and `max_duration_seconds <= 3600`), applied to the task argv the runner puts in the plan:
  the real `SaladRouteProvider.execution_spec` (with `bind_workload` for a late-bound stage, on a
  synthetic composed input digest of the same length, since the real one is not known offline).
  The predicate is a pure function lifted out of `RuntimePackageStore._package`, which refuses
  exactly when it names a reason (behaviour unchanged; a test spies the package path), so a
  change to either the plan's argv or the package's allowlist is rehearsed as deployed. Submit
  admitting what the package refuses is reported as `MISMATCH`. The reverse (submit refusing
  what the package allows) is not: the submit check is deliberately stricter than the package
  (the argv must equal the contract's, the hold must fit the profile, ...).
- **create**: the real guardian (`SaladSafetyService`) runs in-process in a temporary 0700
  directory with a fake Salad transport (the given rate; a group created `stopped`; no network),
  a throwaway ES256 key and the noncredential `FakeSecretResolver`, at `max_open_billable_frames
  = N`. It reserves the stage's route (the stage's workload contract, workload seconds,
  `salad_route_need_seconds` window and candidate hold, synthetic identities). Then the real
  live check's cost check (`salad_live_check._require_exposure_within_cap`) runs on the
  guardian's `status`.
- **start**: the guardian binds the group, the clock advances `S` seconds (default 10, as in A5)
  and one guardian pass reads it `stopped` and empty. The live check's cost check runs on the
  new status, and the guardian answers `ready`.

A cost check fails when one layer admits what the other refuses, in either direction
(`MISMATCH: the guardian admits what the live check refuses` or `MISMATCH: the live check admits
what the guardian refuses`), or when both refuse (for `budget_insufficient`: "the hold does not
cover the guardian's bound"). When the guardian refuses the stage's reserve it has no status for
the live check to read, so the create check also reserves the same route with a probe hold
(10000 c, the selection's maximum) and runs the live check on that status against the stage's
own hold; if the probe is refused too, the live check is reported as not run. A `ValueError` the
guardian raises outside its admission answers (constructing it, its pass, `bind`, `status`) is a
FAIL of the check it happened in ("guardian error during the start check: ..."), exit 1, not
unusable input. The output is plain words: each check, PASS/FAIL, the cents each layer charges and a
`cents: create X vs start Y vs hold Z` line. Exit 0 all pass, 1 any fails, 2 unusable input
(unreadable file, rate not a positive number, frames outside 1..16).

The rate and frame count are the caller's: the operator's recorded frame count
(`max_open_billable_frames`) and the profile machine's published price. Nothing is read from
the live service or from Salad.

### Evidence that it would have caught the three smokes

`tests/test_campaign_rehearse.py` puts each pre-fix behaviour back with `monkeypatch` and
shows the rehearsal fails with the smoke's numbers, and that the same spec passes on current
code (0.20 USD/h, 600 s, hold 10 c, 8 frames):

| smoke | pre-fix behaviour put back | rehearsal on pre-fix | current code |
|---|---|---|---|
| A3 | submit check without the adapted bound; a 32-token template stored by the old adapter | package FAIL, 33 items, MISMATCH | package FAIL by the submit check's own named refusal (no mismatch) |
| A4 | live check charges the whole remaining deadline | create FAIL: guardian 5.91 c, live 12 c, MISMATCH | create PASS 5.91 c |
| A5 | every bound frame counts as start-admitted (old backdate) and the live check charges the whole deadline once a run is seen | start FAIL: live 12 c, MISMATCH | start PASS 5.91 c |

## Consequences

- A spec can be checked against the three known cross-layer bounds in about a second, before a
  paid smoke and before a deploy window is needed to fix what it would find.
- A PASS is a rehearsal, not evidence that a stage ran, and is never recorded as such. The
  command writes nothing outside a temporary directory it removes.
- It exercises the guardian's and the live check's code as deployed in this checkout. Run it
  from the checkout that matches the deployed version.

## Not done (deferred)

- **Approval and admission** are not driven through a store: the rehearsal does not create a
  temporary control database, approve, admit or lease. The cost and package bounds those steps
  hand on are taken from the spec directly.
- **Adapter requests** (`provider_config: {adapt: {profile}}`) are not expanded offline, because
  expansion needs the operator's profiles; such candidates are skipped and the report says
  "no expanded Salad stage to rehearse". Rehearse the stored, expanded spec (`campaign get`).
- **The reservation and the live check's state are a local copy.** The guardian's `reserve`
  body and the live check's `state` (`proposal`, `guardian_deadline`) are built by the
  rehearsal's own `_reservation`, shaped like `salad_server.reserve` builds them, with synthetic
  identities and placeholder resources (2000 mCPU, 2048 MB, one synthetic GPU class when the
  stage is a GPU stage). The cost math reads the workload contract, seconds, hold, rate and frame
  count, not those resources, but a change in how `salad_server` builds the reserve body or the
  live check's state would not be caught by the rehearsal.
- **The trusted server's create/start flow** (`salad_server.preflight`, the pre-send recheck,
  `SaladLiveSession.dispatch`) is not run end to end; the rehearsal calls the cost check those
  paths call, on the guardian's real status.
- The residual of ADR 0292 (a guardian pass that reads the group stopped after the start was
  admitted) is not part of the default run; `--settle-seconds` only moves the pre-start read.
