# ADR 0349: Salad widths above four routes: WAL, one request count, concurrent frame reads

## Status

Accepted; synthetic evidence only. No live run above four routes has been made for this decision.
Extends [ADR 0327](0327-live-check-running-observe-cadence.md) and the request limiter of ADR 0322;
replaces the "one watched route" rule of ADR 0111's executor wiring.

No control schema change (102), no migration, no image, spec, plan or contract change. At four
routes or fewer the guardian's pass, the live config and every `--check-config` line are
unchanged; the stage watcher (item 4) is the one change that also applies from two routes on.

## Context

The width settings allow 64 routes and 16 frames, but above four routes: the rollback journal
jammed under concurrent writers; the guardian counted only its own Salad requests while every
route's live check spent the same key's 240 a minute; a guardian pass read its frames one after
the other, so 16 frames could leave a run unseen for 300 s; and only one route was watched.

## Decision

1. **WAL above four.** A width setting above 4 (control, executor or guardian) needs the control
   database in write-ahead-log mode. `tessera serve` and the executor refuse at `--check-config`
   and at start with `salad_width_needs_wal`: they never go on without having read `wal`.
   - Another journal, or no control database, is a refused configuration (exit 2). Neither
     service creates the database; `tessera init` and `tessera restore` do, on the rollback
     journal.
   - A mode that cannot be read is a runtime failure, so a supervisor may try again. A lock is
     waited out for 45 s first, the control connections' own wait. The executor and both
     `--check-config` exit 1; a real `serve` start exits 78, as for any other unexpected failure
     in that step.
   - The executor checks after it takes the shared maintenance lock, so the mode cannot be
     switched under it and a running compaction still makes it exit 1.
   - `tessera deploy-check` reports `startup.width_journal_mode`: `fail` on another journal,
     `warn` when there is no database or the mode cannot be read (the services' own
     `startup.*` checks then fail), no finding at four or fewer. The guardian does not open the
     control database, so its own width is checked by deploy-check only.
2. **One request count.** When its own width is above 4, each side records its Salad requests in
   `salad-requests.ledger`, next to the guardian's unix socket (a private 0700 directory). It
   holds send times and a one-byte source for 60 s. The shared limit is 220, under the key's 240.
   - A stop is counted and never asked about, delayed or refused.
   - The guardian's P1, P2 and P3 also need room under 220, with their existing reserves.
   - A live check asks before an observe (three requests; all observes together at most 60 a
     minute). A refused observe on a running route reuses the last state. After 60 s it goes
     ahead of the guardian's background polls; after 120 s it is sent anyway.
   - A create or start waits at most 10 s for room before its preflight, then goes on.
   - A lock another process holds past 50 ms leaves that one call uncounted; the next call tries
     again. Any other file error leaves the file alone for 5 s.
   - If the file cannot be used, the guardian keeps its own limit and each live check observes
     at most every 60 s.
   - Deploy-check's `startup.request_budget` fails when a wide executor and a wide guardian do
     not name the same socket.
3. **Concurrent frame reads.** New guardian setting `frame_read_concurrency` (1 to 8, **default
   1**, restart-only, effective only above four frames). A pass takes that many frames at a time:
   the pass thread accounts, prices and picks the polls; the provider reads run side by side;
   the pass thread alone then judges, writes and stops, in frame order. A read's failure or
   timeout is raised in its own frame's turn, exactly where the serial read would fail. IPC is
   answered between batches, never between a read and its judgement. A read is recorded with the
   time it began, so it never counts as fresher than it is.
4. **One watcher per route.** The executor's stage watcher follows every in-flight route, with a
   separate signal snapshot each, from one ticker thread.
5. **Status.** `tessera status` shows the three caps and their minimum (`slots.widths` in JSON).
   When a cap is not reported the minimum is shown as "at most".

### Pass-time model

The unseen gap is `60 + 8(n-1) + 8(ceil(n/K)-1)` seconds for `n` frames read `K` at a time. The
serial share of a frame is three requests and a batch adds two, each at its full deadline.

| 16 frames, K | 1 (default) | 2 | 4 | 8 |
| --- | --- | --- | --- | --- |
| gap, seconds | 300 | 236 | 204 | 188 |

The guardian's admission charge falls with its gap. Control and the live check know only the frame
count and keep charging the serial gap, which is never less.

## Upgrade, mixed versions and rollback

- **An installation already above four on a rollback journal will refuse to start.** Before the
  upgrade, stop every service and run `tessera db journal-mode --to wal`, or lower the width.
- **A new installation above four** needs the same switch once, after `tessera init` and before
  the first start.
- **After a restore the wide services refuse to start.** Backups, and so restored databases, are
  always on the rollback journal: run `tessera db journal-mode --to wal` on the restored state
  directory first. The other rules of a restored database (`held_restore`) are unchanged.
- Restart the guardian and the executor together. An older guardian or executor does not record,
  so until both are new the two are counted apart, as before.
- An older guardian refuses the unknown key `frame_read_concurrency`: remove it before a
  rollback. An older live check refuses the live-config key `shared_request_budget`, which only
  an executor above four routes writes.
- The ledger file may be deleted at any time; counting starts again.

## Limitations

- `serve` reads the mode before it takes the maintenance lock, so an operator who switches the
  journal back in the seconds of a start is not caught until the next start.
- Stops are uncapped by design: 16 frames stopping at once can exceed 220 in a minute.
- The ledger is per guardian socket. Two executor/guardian pairs on one API key count apart.
- A 429 seen by a live check is not passed to the guardian's penalty.
- Read threads open their own TLS connections; the kept-open one stays with the pass thread.
- IPC waits for a whole batch, so on a slow provider an answer can take longer than today.
- With the default of 1, 16 frames still have the 300 s gap. The gain needs the setting.
