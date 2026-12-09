# ADR 0263: An attempt that ends without a manifest emits one closed terminal signal

## Status

Accepted. No schema change. No pinned-image change. Adds one journal action and an
owner-only feed file to the Salad campaign executor, plus one optional field on the existing
`campaign.salad_outcome_recorded` event. No fence, lease, custody, budget, settlement,
failure-class or verdict rule changes. A crash is still classified by the campaign runner from
control's own records (infrastructure, not scientific); nothing here feeds that decision.

## Context

A training run's last attempt of a segment exited early (container exit 1, about 1.6 minutes
in). The guardian reconciled the route, and the outcome was recorded with no manifest. The
executor did journal the end:

```
{"action": "guardian_not_stopped", "attempt_id": "...", "detail": "reconciled"}
{"action": "outcome_recorded", "attempt_id": "...", "detail": "no_manifest"}
```

Nobody was told for a long time. A local notify watcher can only post a must-act notice from
something it can read cheaply. It does not read the executor journal or the control database,
and it should not have to: the database is large, needs the owner credential, and is the wrong
place for a poller. The terminal paths were also not uniform. A finished receipt ended in
`outcome_recorded`. A live check that exited without a receipt ended in `no_receipt_reported`,
a lost route in `route_lost_reported`, and a confirmed group stop in `group_stop_reported`. A
reader had to know all four, and none said why there was no manifest.

### What already logged a terminal line

- A run that wrote a receipt, whether passed, failed or inconclusive, a nonzero exit, a
  guardian-reconciled crash or orphan, a lost lease, or finish retries that ran out: one
  `outcome_recorded` line with the closed detail `manifest` or `no_manifest`. `_finish`
  writes it after `record_outcome` succeeds, and the attempt then leaves the work list, so it is
  written once.
- A live check that exited without a receipt: `no_receipt_reported` (no detail).
- A route lost with no receipt on disk: `route_lost_reported` with the guardian status.
- A route timeout is not terminal by itself. The attempt stays `executing`, and a later pass
  ends it by one of the paths above.

No path leaked stderr, provider text or SQL. The gaps were the missing reason and the missing
single, readable signal.

## Decision

1. **Journal action.** After control accepts a terminal report with no manifest
   (`record_outcome` with no manifest id, `record_no_receipt` or `record_route_lost`), the
   executor journals `attempt_ended_without_manifest` once per attempt. Its detail is one token
   from `salad_no_manifest.NO_MANIFEST_REASONS`: `container_exited_nonzero`,
   `interrupted_after_custody`, `guardian_reconciled` (the guardian reconciled the route and no
   exit code was recorded), `receipt_passed` (a passed run with no manifest: the import or
   upload failed, or no lease was left), `receipt_inconclusive`, `receipt_other`,
   `live_check_no_receipt`, `route_lost_stopped` or `route_lost_reconciled`. Once per attempt
   means an in-memory set plus a 0600 marker, `ended-without-manifest.json`, in the route's
   private directory, so a restarted executor that replays a report journals nothing new. The
   existing `outcome_recorded` line is unchanged, and a normal completion journals only
   `outcome_recorded manifest`.
2. **Control event field.** `campaign.salad_outcome_recorded` carries `no_manifest_reason`
   (the same token) only when the outcome links no manifest. A manifest-bearing event keeps its
   shape.
3. **Terminal-attempt feed.** The executor appends one JSON line per attempt end, with or
   without a manifest, to an append-only JSONL file:
   - Path: `<work_directory>/terminal-attempts.jsonl` by default. `terminal_feed_file`
     (optional, absolute) in the executor config overrides it.
   - The file is 0600 and owned by the executor user. A file that is not private, or is a
     symlink, is refused.
   - Line shape (`tessera.salad.terminal-attempt.v1`, sorted keys, 1 KiB cap):
     `schema`, `at` (UTC, `YYYY-MM-DDTHH:MM:SSZ`), `campaign_id`, `attempt_id`, `stage_key`,
     `outcome` (`manifest` or `no_manifest:<reason>`), `manifest` (bool), `partial` (bool,
     a partial manifest after a provider move), `reason` (null or the token) and `via`
     (`finish`, `no_receipt` or `route_lost`).
   - Feed reasons: the same `salad_no_manifest.NO_MANIFEST_REASONS` tokens as the journal
     action and the event field, from one function (`outcome_reason`, or the route-lost and
     no-receipt tokens), so one attempt has one reason everywhere. Ids that are not plain
     tokens are written as null. No receipt text, stderr, container log, provider status text,
     path or credential is written.
   - The platform has no "segment". An experiment names its segment in the stage key, so the
     feed carries `stage_key`.
   - Once per attempt: at the first signal the executor reads the attempt ids already in the
     feed and its one rotated predecessor. A replayed report, or a restart, writes no second
     line. The first terminal path to report an attempt wins. A group-stop report is evidence, not an
     outcome: it writes no line, and the outcome control accepts writes the journal action and
     the feed line together.
   - Bounded: before an append that would take the file past 1 MiB (about 4000 lines), the
     file is renamed to `terminal-attempts.jsonl.1`, replacing the previous one. Appends use
     `O_APPEND` under `flock` and are fsynced.
   - Never authority: control never reads the feed. A failed write is journaled as
     `terminal_feed_failed` (exception class only), kept pending in memory (at most 256 lines;
     also when the feed could not be read) and retried at the start of later passes. It never changes what was reported to control.

### Why a feed file and not an existing outbox

The repository's outbox, `public_capture_outbox`, is a per-run SQLite delivery journal for
public source metadata, with at-least-once delivery to an authenticated client. It needs a
client and an adapter, and a shell watcher cannot `tail` it. The control event stream
(`campaign.salad_outcome_recorded`) is behind the owner credential and the large database.
The executor journal (stdout) is shared with every other action, and its lifetime is the
system journal's. A small file in the executor's own private directory is something a watcher
running as the same user can `tail -F` with no credential, no argv secret and no database
access. The bound, the closed shape and the once-per-attempt rule make it safe to keep.

## Consequences

- A watcher posts a must-act notice for each line whose `manifest` is false. Until this
  ships, it can match the journal line `"action": "outcome_recorded"` with
  `"detail": "no_manifest"` (and `no_receipt_reported` or `route_lost_reported`). After it
  ships, it can match `attempt_ended_without_manifest`.
- A feed line is a notice, not evidence. The attempt's failure class, retries and settlement
  still come from control.
- Rotation keeps the newest 1 to 2 MiB. A replay of an attempt older than both files would
  write a second line. That needs about 4000 later attempt ends, and a replay that late does
  not happen in practice.
- No schema change, no new table, no migration.
