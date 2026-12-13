# 0297 — Deploys without an idle platform

## Status

Accepted for (a) and (b). (c) is a design here plus its persistence half; the resume change
itself is deferred. Amends ADR 0099 (deploy-upgrade backup step), ADR 0214 (lease guard) and
the v0.104.0 executing-route refusal. No control schema change, no migration, no digest change.

## Context

- Every `deploy-upgrade` copied the whole control database (16 GB on garage) before the migrate
  step, also when the release carries no migration. The copy is the longest part of the stop.
- Restarting control and the Salad executor keeps a running route alive: the executor unit sets
  `KillMode=process`, the live-check child runs in its own session and the restarted executor
  re-adopts it from its marker (ADR 0242; `salad_live_child.py`,
  `tests/test_executor_restart_readopt.py`). Only the guardian restart ends routes: a frame
  whose staged-input ticket was installed never resumes, because the ticket and its served and
  refund budgets were memory-only (ADR 0242 "never resumed" list; observed Dec 10).
- Preflight still refused every plan while a Salad attempt was `executing`, whatever it
  restarted, and applied the lease-lapse gate to a plan that restarts only the guardian (which
  stops no lease renewal).

## Decision

1. **Checkpoint instead of a copy when no migration runs.** New plan field
   `backup_mode: "auto" | "full"` (default `full`; review round 1 made `auto` opt-in) and
   `checkpoint_quick_check` (default `true`). `--full-backup` forces `full` and `--auto-backup`
   forces `auto` for one run; the two flags cannot be combined. A checkpoint leaves no fresh
   `tessera restore` point, so the newest scheduled backup (ADR 0285) becomes the restore point.
   `auto` therefore applies only when the scheduled backup pass receipts show a complete,
   verified scheduled backup no older than `scheduled_backup_max_age_hours` (default 26, range
   1 to 336). Failed, unverified and dry-run passes do not count, and only the receipt files are
   read. The preflight reports the newest such backup and its age (`scheduled_backup`) and warns
   when it is missing or stale. The backup step checks again and copies the receipt into
   `backup.latest_scheduled_backup`. A missing or stale backup falls back to the full copy
   (`backup.effective_mode: full`, reason in `backup.checkpoint_refused`). In `auto`, with the
   services stopped, the
   backup step takes a *schema-unchanged checkpoint* only when the stored schema already equals
   the new release's `LATEST_SCHEMA_VERSION`, so the migrate step is a no-op and the previous
   release can start against the database unchanged. The checkpoint proves the WAL is empty
   (the same `require_no_live_wal` refusal as the full backup), the header is SQLite format 3,
   `page_size * page_count` equals the file size, `PRAGMA quick_check` is `ok` (unless turned
   off), and the file did not change while it was checked. It writes
   `checkpoint-manifest.json` (kind `schema-unchanged-checkpoint`, schema version, bytes, page
   counts, a SHA-256 of `sqlite_master`, the quick-check result) in the usual
   `backup-<UTC>` directory. **Any doubt falls back to the full backup**: an unreadable or
   different schema version, a bad header or size, a failed quick check or a change while
   checking; the receipt records the reason as `backup.checkpoint_refused`. Extra state
   directories always get the full backup. A checkpoint cannot be rolled back with
   `deploy-rollback` (there is nothing to restore: start the previous release); the scheduled
   backups (ADR 0285) remain the restore points.
2. **Control+executor without the guardian, and the guardian alone.**
   - New plan field `readopt_executing_salad` (default `false`). When `true` and **every**
     service is positively recognised as not the guardian, an executing Salad attempt is a
     warning, not a `salad.executing` refusal: the guardian keeps watching every frame and the
     restarted executor re-adopts each child. The lease-lapse gate still applies. Service
     names are free-form and `restart_argv` can run anything, so recognition is an allow-list,
     fail-closed (review round 1): the name is `control` or `salad-executor`, the
     `config_check.program` is not `salad-guardian`, and no word of `stop_argv`/`restart_argv`
     contains `salad-safety`, `salad_safety` or `guardian`. Anything else refuses with
     `salad.executing` and names the unrecognised services.
   - A plan that restarts the guardian still refuses while an attempt executes (the message now
     says why and how to split the deploy), even with `readopt_executing_salad`.
   - A plan whose services are all `salad-safety` skips the lease-lapse gate (warning only):
     the executor is not stopped and keeps renewing. Any other service name counts as an
     executor stop (fail-closed).
   - `--allow-executing-salad` keeps its meaning.
3. **Guardian restart resumes frames with an installed input ticket (design).**
   - The bearer token stays memory-only. What must never reset is the budget: snapshot
     identity, chunks and bytes served, refunds, failure counters.
   - *Persistence half (this change):* `GuardianInputs.budget_record(operation)` returns a
     token-free JSON record (`tessera.salad.input-budget.v1`) for a held or dropped session;
     `restore_budget(operation, record)` seeds the carried budgets so a re-installed ticket for
     the same snapshot continues them. A malformed record, a record lower than what is already
     carried for the same snapshot (chunks, bytes, refunds or any failure counter, compared key
     by key, a missing key counting as zero), or a held ticket refuses with
     `invalid_budget_record` and changes nothing.
   - *Deferred wiring:* (i) an additive guardian column `reservations.input_budget` written in
     the same transaction that sets `input_ticket_installed`, and refreshed at each pass end
     while the session's counters changed; (ii) at start, `_resumable_frame` accepts
     `input_ticket_installed` only when that record restores cleanly, else the frame keeps
     today's `guardian_restart` stop; (iii) the resumed frame holds no ticket, so input reads
     answer `input_unavailable` until the trusted server re-sends `input_ticket` (the existing
     refresh path), which needs the executor or live check to re-deliver the ticket after a
     guardian restart, bounded by the existing delivery retries; (iv) a frame whose workload
     already finished reading needs no ticket at all. Every other "never resumed" condition
     stays. This touches the safety service's resume rule and the live check's delivery loop and
     needs its own review and a live rehearsal, so it is not part of this change.

## Consequences

- With `backup_mode: "auto"` (opt-in), a deploy with no migration no longer copies the
  database while a scheduled backup is recent enough; its backup step costs one quick-check read
  of the file. Without the opt-in (the default `full`), or without a recent scheduled backup,
  the backup step copies the database as before. A release that damages data without bumping
  the schema can then lose at most the writes since that scheduled backup (at most
  `scheduled_backup_max_age_hours` plus the deploy).
- Fixes that touch only control or the executor can be deployed while routes run, with
  `readopt_executing_salad: true` and a plan that omits the guardian. A child already running
  keeps the code it imported; a lazily imported module may come from the new release. This is
  the same risk as an executor crash today and is accepted only by the explicit opt-in.
- Guardian deploys still need no executing route until (3) is wired.
