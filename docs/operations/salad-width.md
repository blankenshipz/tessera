# Running more than four Salad routes at once

Up to four parallel Salad routes need no special setup. Above four, v0.153.0 adds two requirements:
the control database must be in write-ahead-log (WAL) mode, and the executor and guardian must
count their API requests together.

This has been tested with a fake Salad API only. **No live run above four routes has been made for
this change.** Raise the width in steps and watch the first runs. A wider setting does not raise
any budget: every route still holds its own money inside the campaign and program caps.

## The three widths

| Setting | Where | Range |
|---|---|---|
| `salad_max_concurrent_routes` | the provider file of `tessera serve` | 1 to 64; absent means unbounded |
| `max_concurrent_paid_routes` | the executor's config | 1 to 64, default 1 |
| `max_open_billable_frames` | the guardian's config | 1 to 16, default 1 |

They must be ordered: control ≤ the executors' sum ≤ the guardians' sum. The smallest one decides.
`tessera status` shows all three as `Cloud width`. If it says "at most", one of them was not
reported.

One guardian allows 16 at most. For more, run several executor and guardian pairs
([setup](../../deploy/systemd/README.md#several-executorguardian-pairs-adr-0280)).

## Before you start

- Wait until no campaign is running and no Salad route is open.
- Take a [backup](../recovery.md).
- Check the executor's memory. Its unit is limited to 1 GiB, which was sized for four routes. Look
  at `MemoryPeak` and `MemorySwapPeak`, and raise `MemoryMax` with a drop-in if they come near the
  limit ([executor memory](../../deploy/systemd/README.md#executor-memory)).

## Steps

1. **Stop** `tessera serve`, the executor, the guardian and anything else that opens the control
   database.
2. **Switch the database to WAL**:

   ```sh
   tessera db journal-mode --state-dir STATE --to wal --dry-run
   tessera db journal-mode --state-dir STATE --to wal
   ```

3. **Share the request count.** Give the guardian a `unix_socket` (with `proxy_uid`), and set the
   executor's `guardian_socket` to the same path. Both then count in one file beside the socket,
   under a shared limit of 220 requests a minute. Stops are counted but never delayed.
4. **Set the widths**, guardian first, then executor, then control. In the provider file, also set
   `salad_guardian_max_open_billable_frames` to the guardian's value, so that cost estimates match
   what the guardian charges.
5. **Consider `frame_read_concurrency`** in the guardian's config (1 to 8, default 1). It takes
   effect only when `max_open_billable_frames` is above four. It shortens the time a run can go
   unseen, and with it the extra money each hold must cover:

   | At 16 frames, with | 1 | 2 | 4 | 8 |
   |---|---|---|---|---|
   | longest unseen gap | 300 s | 236 s | 204 s | 188 s |

   Control's own estimate keeps using the longest gap.
6. **Check**: run `tessera deploy-check` with `--state-dir` and the service commands
   ([startup checks](../deploy-check.md#startup-checks)).

   | Finding | Passes when |
   |---|---|
   | `startup.route_width` | the three widths are in order |
   | `startup.width_journal_mode` | the database is in WAL mode |
   | `startup.request_budget` | the executor and guardian name the same socket |

7. **Start** the guardian, then control, then the executor. Restart the guardian and executor
   together, never only one of them.

### If a route is still open when you widen

Drain the routes first; that is the supported way. The money held for an open route was sized for
the old, shorter unseen gap, and widening does not raise it.

If the guardian does restart with more frames (for example from 1 to 4, or from 2 to 6) while a
route is open, and it resumes that route, the route takes the slower of its old and new silence and
poll limits. Without this, a normal pass over more than two frames could look like a missed poll and
stop a healthy run. The limits are never shortened, and the route's deadline and running time stay
as they were. The restart itself is still judged by the old limits, so a route that was unseen for
too long is stopped, not resumed.

## If a service does not start

`salad_width_needs_wal` means a width is above four and the database is not in WAL mode. This also
happens:

- after `tessera init`, because a new database is not in WAL mode;
- after `tessera restore`, because backups are never in WAL mode.

Stop the services and repeat step 2 on that state directory, or lower the width to four.

## Go back to four or fewer

1. Stop the services and set the three widths to 4 or less.
2. Remove `frame_read_concurrency` before you install an older guardian; it refuses unknown keys.
3. Start the services. The database can stay in WAL mode. To switch back, use `--to delete` while
   everything is stopped.

## Known limits

- Sixteen routes that stop at once can exceed 220 requests in a minute, because stops are never
  held back.
- Two executor and guardian pairs that share one API key count their requests separately.
