# ADR 0267: The request gate survives a reader lock-out; shorter reader lock-outs and holds

## Status

Accepted. No schema change and no migration. Narrows the API request gate (the
`readiness_gate` middleware over `backend_status`) for one failure, a lock wait. Every fence,
lease, custody, budget, settlement and authority check is unchanged. Executor pinning is
unchanged. Builds on ADR 0248 (executor write retry), ADR 0251 (control read transactions) and
ADR 0258 (route proposal short writer lock).

## Context

Under load (three Salad stages, the executor and the runner) the executor's
`GET /worker/execution-grants` poll answered HTTP 503 in bursts. The worst burst was eight 503s
between 20:34:52Z and 20:35:21Z on 5 December 2026, four seconds apart. The garage journal
also has a control `slow_write_transaction op=runner_connection held_ms=34773` logged at
20:35:24Z, and the executor's `command_write held_ms=31229` logged one second later. Over
15:00–22:35Z there were 276 `runner_connection` lines, eight of them at 5 s or longer.

Findings, each marked by how far it is established:

1. **Where the 503 comes from (proved in code and tests).** No grants code returns 503. The
   only 503 a worker route can get is the request gate's "Control plane is not ready." The gate
   opens a fresh read-only connection with a 2 s timeout for every request. Any
   `sqlite3.Error`, including "database is locked", becomes `state_unavailable` and 503 for
   every route, not only grants. The 4 s spacing matches the poller's 2 s interval plus the
   probe's 2 s wait (inferred from timestamps). The gate also ran that blocking probe directly
   on the event loop, so while readers were locked out each request stalled every other answer
   for 2 s. Measured on the parent commit: a `/health/live` call made during a locked probe took
   1.71 s.
2. **What locks readers out (mechanism proved on synthetic databases; which one happened live
   is inferred).** The control database is in rollback-journal mode (`store.py`, ADR 0248, ADR
   0251; WAL is a separate change still under review). There, a writer holding RESERVED during
   `BEGIN IMMEDIATE` does not block readers. Readers wait only while a writer holds PENDING or
   EXCLUSIVE, which happens in two cases:
   - (a) The writer's dirty pages outgrow the 2 MiB default page cache, about 500 pages, and
     SQLite spills them mid-transaction. Readers are then locked out until COMMIT.
   - (b) The writer reaches COMMIT while another connection still holds a read lock. It waits
     with its 45 s busy timeout, and new readers are refused the whole time.

   Both reproduce: the gate's probe fails with SQLITE_BUSY after 2 s. Either fits a ~35 s
   `runner_connection` line with no `OperationalError`. Which one, and which reader (in b), was
   not observable from the existing logs: `held_ms` did not separate the lock wait, the body
   and the COMMIT.
3. **A long runner hold on every tick (proved on a synthetic database; live size inferred).**
   The idle-release sweep (`_free_idle_releases` → `idle_slot_holders` → `recorded_attempt_ids`
   → `_spell_start`) runs inside one `runner_connection` on every tick while stages are in
   flight: heartbeats and lease renewals keep moving the idle marker. It calls `_spell_start`
   once per idle campaign. The code never runs ANALYZE, so SQLite picks
   `events_by_project_cursor` and walks every event of the project with two `json_extract` calls
   per row. With 100,000 events and 160 campaigns this took 6.8 s with a warm page cache on the
   development box. The live database is about 12 GB on a host with about 0.84 GB of RAM
   available, so it is likely slower there, but that is not measured. While this runs the
   runner holds RESERVED, so other writers wait (the executor's 31 s `command_write`), but
   readers do not. On its own it explains writer contention, not the 503s.
4. **Not established.** Whether `sqlite_stat1` exists on the live database, which reader held
   the lock in case (b), and the share of fsync or page-cache I/O under swap. Other per-tick scan
   candidates from a code read were not measured or changed: `waiters_ahead` for project-limit
   waits, the slot-ledger heartbeat scan, and `EmitIndex.refresh`.

## Decision

- **Request gate.** `RequestGate` (in `deployment.py`) wraps `backend_status`. It reuses the
  last fresh `ready` verdict only when all of these hold:
  - the probe failed with SQLITE_BUSY or SQLITE_LOCKED (primary code in the low byte);
  - the database file has the same device and inode as at that fresh probe;
  - that probe was at most `REQUEST_GATE_LOCKED_REUSE_SECONDS` (60 s) ago.

  Everything else is answered fresh as before: a missing or replaced file (restore), any other
  SQLite or OS error, `schema_mismatch`, and `recovery_hold`. A fresh refusal forgets the
  remembered verdict. The verdict's age counts from when its probe started, and a `ready` whose
  probe started before the latest fresh refusal (a concurrent probe) is not remembered.

  Residual risk: `schema_mismatch` is only refused fresh when the probe can read the schema.
  `tessera migrate` (`migrate_state` in `store.py`) does not take the maintenance lock, so an
  in-place migration run while the service is running can lock readers out. For up to 60 s the
  gate then cannot see the mismatch, admits requests on the remembered verdict, and a request
  whose lock wait ends after the migration commits may run old code against the newer schema;
  no request re-checks the schema version. Requests already running had this exposure before.
  Operators must stop the service before migrating, as CONTRIBUTING.md says and deploy-upgrade
  does.

  The admitted request answers from its own connection after it waits out the lock (busy
  timeout 45 s), and re-checks credentials, recovery state, tenant and fences in its own
  transaction. The grants listing is therefore never stale: only the gate's verdict about
  schema and recovery state is reused, never data. A held restore was already admitted for
  forensics, and every mutation re-checks `control_recovery` inside its transaction. A request
  admitted by a fresh probe could already run up to 45 s after that probe.

  `/health/ready`, `backend_status` and the Salad live check's control-readiness read stay
  fresh reads.
- **Off the event loop.** The gate runs its probe in the thread pool
  (`run_in_threadpool`), so a locked probe no longer stalls other requests.
- **Spill threshold.** Control connections set `PRAGMA cache_spill = 8191`
  (`CONTROL_CACHE_SPILL_PAGES`, about 32 MiB at 4 KiB pages). A writer with fewer dirty pages
  no longer takes EXCLUSIVE in mid-transaction, so readers wait only during its COMMIT. Larger
  transactions still spill. The value is not a multiple of 256 on purpose: SQLite also uses the
  argument's low 8 bits as the on/off test, so 256, 4096 or 8192 would silently turn spilling
  off altogether (8 or 16 would not).
  Memory is bounded by the threshold for the one writer that holds RESERVED.
- **Shorter tick hold.** `_spell_start` filters on `+r.project_id`, the same planner hint already
  used in `campaign_release_scope.py`, `stage_rejections.py` and `campaign_stuck.py`. It now
  reads the three rare resume event types through `events_by_type_cursor`. Results are
  identical. On the synthetic database above it went from 6.8 s to under 10 ms.
- **Instrumentation.** A slow `runner_connection` line now also carries `wait_ms` (waiting for
  the write lock), `body_ms`, `commit_ms` (COMMIT, which in rollback-journal mode includes
  waiting for readers), `changes` (rows changed) and `site=<file>:<line>:<function>` of the
  `with` statement. When the gate's probe runs out of lock wait it logs
  `request_gate_lock_wait sqlite_errorcode=... probe_ms=... verdict=reused_ready|refused
  age_ms=...`, at most once per 5 s. The connection-pragma line includes `cache_spill`. None of
  these carry SQL, bound values, rows or secrets.

## Consequences

- A reader lock-out shorter than the executor's 15 s control timeout no longer fails the grants
  poll or any other request, provided the gate saw a fresh `ready` within the last 60 s: the
  request is answered slowly from live data. This is proved by test, where the parent commit
  answered 503.
- A longer lock-out now ends as a client timeout (transient in the poller, the same handling as
  a 503), not a 503.
- Requests that wait out a lock each hold a thread-pool worker for up to the lock's length.
- The next incident should explain itself: `commit_ms` near `held_ms` means case (b) or I/O, a
  large `body_ms` means work under the lock, and `site` names the block.
- Not fixed: the other per-tick scan candidates, which reader holds the lock in case (b), and
  I/O under memory pressure. If the live database is in fact in WAL mode (check the
  `sqlite_connection scope=control journal_mode=` line), these changes are harmless there, but
  the reader lock-out explanation would not apply.
- Follow-up: `tessera migrate` should take the exclusive maintenance lock, so an in-place
  migration cannot run under a live service (see the residual risk above). Not implemented here.

## Tests

`tests/test_request_gate_lock_wait.py`:
- a grants poll during a held EXCLUSIVE lock returns 200 with live data, where the parent
  commit returned 503;
- no recent fresh verdict still gives 503, and the fresh probe still reports
  `state_unavailable`;
- `/health/live` is not stalled by a locked probe;
- the reuse rule: lock codes only, same file, age bound, a fresh refusal forgets the verdict;
- age counts from the probe's start, and a late `ready` from a probe that started before a
  concurrent refusal is not remembered;
- the log line;
- a 2000-page writer no longer locks readers out, where a plain connection still does;
- the slow-line fields, with no data logged;
- the `_spell_start` query plan.
