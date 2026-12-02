# 0242 — Runs survive a safety-service or executor restart

## Status

Accepted. Amends the restart rule of the Salad safety service (`docs/salad-safety-service.md`,
"Stop, exit and reconnect": every retained operation is stop-only after a restart) and the
executor's live-check launch (ADR 0160 resume path). The guardian gains one `service_state`
table and one reservation column (`input_ticket_installed`), created in place by its own schema
code; control's database is unchanged.

## Context

- **Guardian restart.** A restart of the safety service set `recovery=1` on every reservation
  at startup, with stop cause `guardian_restart`. Any crash, OOM kill or restart therefore
  stopped every running paid job, each costing one infrastructure retry.
- **Stale socket.** A unix socket left by a crash aborted the next start with `unsafe_socket`.
  The example unit restarts on failure, so the service looped on that refusal with no alert.
- **Executor restart.** The executor ran the live-check child with `subprocess.run` and
  captured pipes under the default `KillMode=control-group`. An executor crash, OOM kill or
  restart killed the child after its create or start. The route was left with effects and no
  receipt, the resume path could only report a group stop or a lost route, and the paid run
  was lost.

## Decision

1. **Bounded guardian resume.**
   - Each loop pass records `service_state.alive_at`, at most once a second.
   - At start, the outage is now minus `alive_at`. A missing, unreadable or future value is an
     unbounded outage.
   - When the outage is at most `restart_resume_seconds` (guardian config, int 0..600, default
     120; 0 = off), a frame stays armed, without a stop cause. This needs every rule a running
     pass checks to still hold with the outage counted: the configured heartbeat-silence and
     missed-poll bounds (ADR 0238, default the admitted pass gap) on the service and in the
     guardian's assignment, and the stop and route deadlines.
     Nothing is reset or renewed by the restart.
   - Never resumed:
     - recovery set or a stop cause;
     - uncertain allocation, budget fence, unknown rate, pending allocation change (ADR 0226);
     - needs-operator watch, lost-create resolution, create rejection, deleted group (ADR 0228);
     - an unconfirmed or needs-operator lost-create absence clock (ADR 0238);
     - unbound after a create admission;
     - an installed staged-input ticket, which is memory-only by design (persisted as
       `input_ticket_installed` before install);
     - a pre-start read retry in progress;
     - a frame that already resumed 3 times.
   - One transaction writes `guardian_restart_resumed` (`outage_seconds`) for each resumed frame
     and today's `guardian_restart` stop-only recovery for every other.
   - State a restart loses that only limits provider reads (exit-watch counters, the daily
     read budget, poll schedules) is harmless to lose; the 3-resume cap bounds a crash loop.
2. **Stale socket.**
   - At start the socket path is `lstat`-ed in the private socket directory. A socket owned by
     this user whose `connect()` is refused has no live peer and is removed
     (`stale_socket_removed`), after re-checking the inode.
   - Anything else refuses `unsafe_socket` with a closed detail. `not_a_socket`,
     `foreign_owner` and `unsafe_directory` exit 2, since the operator must fix the path.
     `live_peer` and `probe_failed` exit 1, so the unit restarts.
   - The refusal is written to stderr and to the health file (`alert: "unsafe_socket"`).
3. **Live-check child survives its executor.**
   - `salad_live_child.spawn` starts the child in its own session (`start_new_session`). Its
     stdin is `/dev/null` and its stdout/stderr go to 0600 files (never pipes) in a private
     sibling directory `receipts-child/`. The receipt directory itself must stay empty for the
     live check.
   - An atomic owner-only marker `child.json` (`tessera.salad.live-child.v1`) records: pid,
     `/proc` start ticks, boot id, exact argv, receipt directory, launch time and wall-clock
     deadline.
   - The executor waits by polling. On the deadline it sends SIGTERM to the child's process
     group, then SIGKILL after 5 s, only while the leader still matches. It then raises
     `RouteTimeout` as before.
4. **Re-adoption.**
   - On resume, before reading the receipt, the executor adopts a marked child only when its
     marker is private and well formed and the live process matches on all of: start ticks,
     boot id, process group and exact cmdline.
   - An adopted route is in flight (concurrent mode) or waited on (serial mode). It is never
     launched again, and it finishes through the same receipt import, timeout and no-receipt
     tails as a launched route.
   - A mismatch (pid reuse) or a gone process takes the unchanged resume path.
   - Control's one-use claim nonces still refuse any second create or start.
5. **Units.**
   - The executor unit sets `KillMode=process` and `OOMPolicy=continue`.
   - The guardian unit documents the resume bound and the socket rule. It does not delete the
     socket blindly in `ExecStartPre`.
   - The upgrade preflight still refuses while a Salad route executes: an upgrade would replace
     the installed code under a child that keeps running.

## Consequences

- A guardian restart shorter than the configured heartbeat-silence and missed-poll bounds
  (ADR 0238; default the admitted pass gap), with the outage counted and never past the 120 s
  ceiling, keeps healthy frames armed, so a guardian restart no longer costs a run.
- An executor crash, OOM kill or plain restart no longer costs a run once the child's marker
  is written.
- Every doubt still falls back to today's stop-only or route-lost path.
- The guardian constructor defaults the bound to 0 (tests and embedders keep today's
  behaviour); the config file default is 120.

## Not done

- A crash in the milliseconds between `Popen` and the marker rename leaves an unmarked child,
  which takes the old route-lost path.
- An adopted child's deadline uses the wall clock, so a large clock step shortens or extends it.
- The descriptive stage watch is not resumed for an adopted route.
- While the executor is down, its other held leases are not renewed for the restart gap.
- With `/proc` hidden (`hidepid`, `ProtectProc`), adoption fails closed into the old path.
- Restart drills run against fake clocks and fakes in this repo. A live drill against the
  deployed control server and safety service has not been run.
