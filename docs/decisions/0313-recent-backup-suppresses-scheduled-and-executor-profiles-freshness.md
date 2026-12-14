# ADR 0313: A recent verified backup stands in for a scheduled one; the executor profiles file is fingerprinted

## Status

Accepted. Narrows ADR 0285 and ADR 0311 (scheduled backup) and ADR 0304 and ADR 0312 (stale
operator config). A new ADR rather than amendments, because it changes two decisions that both
grew out of the same deploy night and each is small. No route, schema, migration, spec, plan or
contract digest change; two additive policy keys and two additive receipt/health fields. Widths,
frames, caps, the first-call deadline and first-step requeue are unchanged. Control restart only.

## Context

1. `tessera deploy-upgrade` takes a full, services-stopped backup into the same `backup_root`
   (about 17 GB on the live host). Seconds after control started, the retention timer's
   scheduled pass found the live event watermark a few events (12) ahead of that backup, so it
   was not `up_to_date`, and the interval since the last scheduled attempt had passed, so it
   took another full backup. Each deploy therefore wrote two fulls, and a third stayed until the
   disk-pressure pass pruned it, doubling disk churn for no recovery gain.
2. ADR 0312's health alert covers the files `tessera serve` records at start. The executor
   config is recorded, but the executor profiles file it names (`profiles_file`, e.g.
   `salad/profiles.json`) was not: an edit to it after start was only noticed by the per-launch
   copy comparison, which refused (`operator_profile_mismatch`) when the edited entry differed
   and said nothing in health.

## Decision

1. **Recent verified backup.** In a timer pass, after the newest verified current-schema backup
   is found and the live watermark is ahead of it (not equal: `up_to_date`; not behind: the
   existing regressed path backs up), the pass ends `skipped` with reason
   `recent_verified_backup` when that backup is younger than `scheduled_backup_recent_hours`
   (new key, default 6, 0 to 168, 0 turns it off; capped at `scheduled_backup_interval_hours`)
   and, if `scheduled_backup_recent_max_events` is set (new key, default null, 0 to
   10,000,000), the watermark delta is at most that bound.
   - It counts like `up_to_date`: an attempt for the interval (no one-hour failure retry, no
     alert), "last good" for the deferral staleness check, and `up_to_date` in
     `backups.scheduled.status` (reason kept). The receipt gains `recent_backup`
     (`created_at`, `age_seconds`, `window_seconds`, `event_delta`, `max_events`,
     `suppresses`; no path).
   - The interval after such a skip runs from the backup's `created_at`, not from the skip, so
     a backup is due at most one interval after the recent one: the skip never stretches the
     gap between backups beyond what the interval already allowed.
   - Only verified backups count (the same `newest_verified_current` the up-to-date check
     uses), so a broken newest backup never suppresses; an older verified one does only if it
     is itself within the window. A backup stamped more than 5 minutes ahead of the pass clock,
     or with no readable time, never suppresses.
   - Manual passes and `--force` are never suppressed: an operator asking for a backup gets one
     (still subject to `up_to_date` for a manual pass, as before).
   - The skipped pass still runs the post-pass prune and quarantine purge like `up_to_date`.

   **Why 6 hours.** The deploy-to-start gap is seconds to minutes, so any window covers the
   observed case; 6 hours also covers a maintenance session of several deploys and restarts
   (on the night above, four deploys within about two hours), each of which writes its own
   verified backup. A longer window would not save more
   disk (the interval, default 24 hours, already bounds how often a backup is taken) but would
   leave more events unbacked if the interval is short, hence the cap at the interval: with a
   1-hour interval the window is 1 hour. The event bound is off by default because the age
   bound already caps the exposure and the event count says little about the size of a change;
   an operator who wants "only skip when almost nothing happened" can set it.

2. **Executor profiles file fingerprinted.** At start, when `--salad-executor-config` names a
   readable config, the absolute `profiles_file` it names is recorded with the other files
   (kind `executor_profiles`, validated by the profiles loader). A change after start holds
   every Salad launch as `operator_config_stale` (ADR 0304), exactly like a change to the
   executor config, and raises the ADR 0312 health alert. It is launch-only, like the executor
   config: `tessera serve` does not load it at start, so a removed, unreadable or invalid one
   is listed in `fix_first_files` and `launch_only_files` with "launches cannot proceed on it";
   a valid change has the restart remedy (restart control, or undo the change).
   - Health's `stale` view gains `stale_kinds` (`[{file, kind}]`, names only), since a served
     `profiles.json` and the executor's `salad/profiles.json` can share a name. The launch-only
     classification is now decided per recorded path, not by name.
   - If the profiles path is also a served file (the same path passed as
     `--salad-campaign-profiles`), it is recorded once as a served file and keeps the restart
     reason.
   - If the executor config changes to name another profiles file, the config is stale (it
     changed) and its own validator judges the new target. The file recorded at start stays in
     `stale_files` if it changed but is never asked to be fixed or named invalid, because it is
     no longer the executor's copy. A restart records the new pair.
   - An executor config that cannot be read at start records no profiles file (the launch is
     refused on the config as before).
   - Consequence for launches: an executor profile edited after start now holds (fail closed,
     resumes when undone or after a restart) instead of being refused as
     `operator_profile_mismatch`. A copy that already differs at start is still refused.
     This includes an after-start edit that makes the executor copy match control's profile: it
     now holds until a restart or undo (fail closed) instead of launching at once. The remedy
     for such an edit also says the executor's profiles copy must match control's profile, or
     the stage is refused as `operator_profile_mismatch` after the restart.
   - The `recent_verified_backup` skip explains a stale backup age (hides `backup_stale`) only
     while the backup it stood in for is itself younger than 24 hours.

## Consequences

- One full backup per deploy instead of two; the disk-pressure prune no longer has to clean a
  third full after each deploy.
- An operator relying on a scheduled backup right after a deploy gets none until the window
  ends and the interval (counted from the deploy backup) is due; `--force` or a manual pass
  still backs up at once.
- The executor profiles file is read (hashed) at start and on each launch check, as the
  executor config was; nothing else in the executor config is opened.
- ADR 0312's note that an executor profiles file reached only through
  `--salad-executor-config` is not in the recorded set no longer holds.

## Tests

`tests/test_backup_schedule_recent.py` (deploy backup 2 minutes old with 12 newer events is
skipped and not due for the interval; older than the window, an unverified newest, a future
stamp, window 0, the interval cap, the event bound, manual and force back up; a regressed
watermark keeps the existing behaviour; key ranges). `tests/test_operator_config_executor_profiles.py`
(unchanged is fresh; an edit is stale with the health alert; removed or invalid is fix-first,
launch-only; same-name files classified per path; retargeted profiles file; no paths leaked).

## Amendment (v0.147.1): an unparseable executor config does not retire the profiles file

Only a readable config that names a different profiles file retires the file recorded at
start. Before, a config edited into something that cannot be read or parsed also counted as
"names another file", so a removed or invalid recorded profiles file was left out of
`fix_first_files`, `launch_only_files` and the hold's `invalid` list (it stayed in
`stale_files`, so the hold itself was correct). Now an unknown target is not a retirement: the
recorded file stays the executor's last known copy and is checked by its own validator until a
readable config names another one. `tessera serve` already registers the executor config's own
validator (`cli._operator_config_validators`: the config must parse and its profiles file must
load), so an unparseable config is named fix-first and invalid as well; `record` adds no
default validator. Tests: `tests/test_operator_config_stale_hold.py` (unparseable config with
the profiles file removed, or invalid; a valid retarget still retires the old file).
