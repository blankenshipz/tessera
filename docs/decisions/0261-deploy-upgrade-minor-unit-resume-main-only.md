# ADR 0261: deploy-upgrade tolerates an already-broken minor unit, resumes from a recorded step, and runs from main only

## Status

Accepted. No schema change (the deploy receipt gains fields; the plan schema is unchanged).
Amends [ADR 0099](0099-deploy-upgrade.md) (the checked upgrade command).

## Context

Two deploys halted at `health:development-poll`. That unit's worker credential had been rejected
since before either deploy started, so the unit could never become healthy, and the halt said
nothing about the release. The remaining steps (executor pin, migration record, service starts)
were then finished by hand, which the operating rules forbid because no receipt covers them. One of
the two deploys also ran from a merge branch rather than `main`, and `main` trailed the deployed
commit for about a minute.

## Decision

1. **Core and minor units.** `CORE_SERVICES = {control, salad-executor, salad-safety}` is fixed in
   code. Right before the stop, after the lease recheck, every plan service is probed once and the
   result is recorded as `pre_deploy_health` (healthy flag and the probe's short reason, never file
   or response content). When the services start, a minor (non-core) unit that was unhealthy in
   that snapshot and is still unhealthy after its health wait is recorded as a warning step
   (`health:<name>`, `ok: true`, `warning: true`), its service row is marked `tolerated`, a line
   is added to `warnings`, and the later services still start. A minor unit that was healthy before
   and fails after halts, as before. A core unit always halts. A restart command that fails always
   halts. The restore path before the migrate uses the same rule.
2. **Resume from a recorded step.** `--resume-from STEP --receipt PATH --execute` continues an
   interrupted run. Only the idempotent steps after the migrate are resumable: `config-fixes`,
   `install-venvs`, `restart:<service>`, `health:<service>` and `smoke` (`resumable_steps(plan)`).
   The stored receipt must sit in the plan's `receipt_dir`, have an intact digest, be from an
   execute run that failed, name the plan's `source_revision`, come from the same installed release,
   and record a post-migrate schema equal to the stored schema, which must be the latest (the extra
   state directories too). The requested step must be exactly the receipt's failed step (a failed
   `install-venv:<venv>` maps to `install-venvs`); an earlier step is refused as already passed, a
   later one as skipping the failed step. Every step from there on runs. Services before a resumed
   start point get a health wait, not a restart, and a down core unit there fails the resume;
   `health:<service>` waits for health without a restart. In both, a health file counts only if
   it was written at or after the resume's own start (`resume.resumed_at`), so a killed old
   process's file never counts while a live one, which keeps writing, still passes. A resume
   refuses while a stoppable service it would restart reports healthy: every service at
   `config-fixes` or `install-venvs`, `<service>` and the ones after it at `restart:<service>`,
   the ones after it at `health:<service>`. A resume runs no lease or executing-Salad guard, so
   it never restarts a unit someone started by hand after the halt; stop it first, or run the
   full upgrade with its guards. A config-fixes or install-venvs resume's preflight leaves out
   the services' `--check-config` runs (the venvs may be half installed; the smoke runs them
   afterwards). A receipt is resumed once: a later receipt in `receipt_dir` whose `resume` block
   names its digest marks it resumed, and a second resume of it is refused (resume from the
   latest receipt instead). A resume blocked at its `resume-check` changed nothing and does not
   count; an unreadable deploy receipt in the directory refuses. The new receipt has a `resume` block,
   carries the old backup (and its config copies, so `deploy-rollback` still works) and the old
   `pre_deploy_health`, so rule 1 applies on resume too. A resumed config-fixes step reuses the
   recorded config copies, and refuses when copies exist but were not recorded.
   The new receipt also carries the recorded restart, virtualenv install and agent manifest rows the
   resume does not repeat (`carried_from` names their receipt). `resume-check` refuses when one is
   missing or the virtualenv or manifest changed since. A resume at `verify-services` or `smoke`
   checks every service's health again (`recheck-health:<service>`) without restarting it; a failed
   recheck resumes at `verify-services`, or at `smoke` when the plan has no such step.
   Amended: the executor source pin is refreshed in its own resumable step, `refresh-source-pin`,
   after the installs and the release link and before the first restart. It was part of
   `config-fixes`, where it recorded the source the install then replaced. Like the link switch it
   runs at every resume point, so a resume at `smoke` of a receipt written before the step existed
   also ends with the right pin; a failure there is resumed at the step the resume itself was at.
3. **Main only.** The preflight (dry run and execute, and a resume) adds `source.main_only` to its
   blocking list unless the checkout at the plan's `repo_root` (default: the working directory) is on
   branch `main` with HEAD equal to `source_revision`. A plan without `source_revision` is refused.
   Nothing is stopped when it refuses. A queued deploy (`deploy-request create`, ADR 0165) applies
   the same check when the request is made, so a request whose `repo_root` checkout is not on
   local `main` at the release is refused then, not failed for good at its one fire.

## Consequences

- A deploy is no longer held hostage by an unrelated minor unit that was already down, and the
  receipt still names that unit. Finishing a deploy by hand is no longer needed: a resume is
  receipted.
- The core set is matched by service name. A plan that names its executor `executor` makes it a
  minor unit; the example plan now uses `salad-executor`. Follow-up: a plan field (or a check that
  refuses an unknown name for a service whose program is a core one, from `config_check.program`)
  would close that gap.
- A tolerated minor unit still waits its full `health_wait_seconds` before the run moves on.
- A resume does not run the lease guard; instead it refuses while a stoppable unit it would
  restart is up. A service without `stop_argv` is never stopped, so it is not checked; a resume
  restarts it as a fresh run would.
- The resume mark is the later receipt, which is written when the resume ends. A resume that
  crashed before writing its receipt leaves the old receipt resumable; its steps are idempotent.
- Tests replace the main-only guard with an autouse fixture (`tests/conftest.py`); tests marked
  `real_main_only` keep it.
