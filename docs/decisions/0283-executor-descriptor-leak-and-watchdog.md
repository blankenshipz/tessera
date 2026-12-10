# ADR 0283: Control connections are closed per call; the Salad executor exits when it cannot work

## Status

Accepted. No schema change, no migration, no new endpoint or store command. Lease, epoch, guardian,
custody and restart-survival rules ([ADR 0242](0242-restart-survival.md)) are unchanged. The
example executor units gain `LimitNOFILE=4096`. The executor configuration gains one optional
field, `watchdog_max_consecutive_failures` (2 to 1000, default 6). Left out, the default applies.

## Context

A live Salad executor stopped working when it reached its soft open-files limit of 1024. About
half its descriptors were open on the control database and half on its WAL. For the next 26
minutes every health write, registry heartbeat and work listing failed, every 10 s. The process
did not exit, so `Restart=on-failure` never restarted it. After a manual restart it leaked again,
about 10 to 15 database connections a minute, while one attempt was re-deferred on the guardian's
frame limit every pass.

`RemoteExecutionStore.get` (and five other store methods) opened their connection with
`with _connect(path) as db:`. Python's `with connection:` commits or rolls back, but it does not
close. On Python 3.11 and later, every `sqlite3.Connection` is in a reference cycle, because its
statement cache is an `lru_cache` wrapped around the connection. So an unclosed connection is
freed only by a full cyclic garbage collection. A long-running process with a large heap runs one
rarely. Until then the connection keeps one database descriptor, and in WAL mode one more for
the WAL.

The executor reads a route through `RemoteExecutionStore.get` several times a pass: `route`,
`guardian_stop`, `guardian_capacity`, `guardian_frame_limit`, `guardian_final`,
`record_custody_evidence`, and the trusted importer and observer. A re-deferred attempt costs
two or three of these reads every pass. At a 5 to 10 s poll, that is roughly 12 to 36 unclosed
connections a minute, which matches what was observed. Heartbeat, renewal, deferral records and
work listing were already closed with `try`/`finally`.

## Decision

1. `store._connected(path)` is a context manager. It commits or rolls back exactly as
   `with connection:` did, and then always closes. Every `with _connect(...) as db:` in
   `tessera_control` now uses it: `remote_execution` (`get`, `list`), `salad_live_check`
   (`dispatch`, in the live-check child), `salad_server.preflight_authority` (guardian),
   `admin`, `autonomy` and `agent_sandbox`. `tests/test_executor_fd_bound.py` runs 200 deferred
   passes and 200 of each route read with the cyclic collector off. Before the change, the open
   database handles grew by 600 and 200. After it, they grow by 0.
2. `tessera_worker.service_watchdog.ServiceWatchdog` ends the executor with exit code 1
   (`RUNTIME_FAILURE`, restarted). It never uses 2, which means a refused configuration and is
   not restarted. It exits in two cases:
   - After `watchdog_max_consecutive_failures` failed health writes in a row, or as many failed
     registry heartbeats in a row. Each kind has its own counter, and a success of that kind
     resets it. The heartbeats counted are the pass's own and the keepalive thread's. A
     heartbeat that gave up waiting for a database lock is not counted, because the existing
     heartbeat persistence thread rides those out.
   - A refusal that a restart cannot fix is not counted either, for any kind. That is a
     control-store refusal (`Forbidden`, which covers an unknown, revoked, expired or retired
     worker credential; `Conflict`, such as a fenced lease or stale epoch; `NotFound`), a class
     named `Unauthorized` or `PermissionDenied`, or an HTTP 401, 403, 404 or 409, anywhere in
     the cause chain (`service_watchdog.refusal`). A refusal that wraps an `OSError` or
     `sqlite3.Error` is a real failure and still counts. A refusal neither adds to nor resets
     the count: real failures on either side of it are consecutive, and only a success of that
     kind resets. The executor keeps running and logs `heartbeat_failed` as before; the
     watchdog keeps a per-kind `refused` tally. Without this rule a refused credential would
     exit the executor every minute and, with `StartLimitIntervalSec=0`, restart it forever.
     Real write failures (`OperationalError`, `OSError`, timeouts other than lock waits, and
     anything unclassified) still count. Descriptor exhaustion still exits at once, even inside
     a refusal.
   - At once, when an error from a health write, heartbeat, work listing, breaker save or loop
     step shows the process is out of descriptors. That means `OSError` with `EMFILE` or
     `ENFILE` anywhere in its cause chain, or SQLite's "unable to open database file" while the
     process holds nearly its soft limit.

   Before exiting, it writes one JSON line: `{"action": "watchdog_exit", "reason": ...}`. It then
   calls `os._exit`, because a normal interpreter exit would wait for non-daemon route threads.
   Route children run in their own session and survive (`KillMode=process`). The restarted
   executor adopts them from their markers (`route_adopted`, ADR 0242).
3. When `NOTIFY_SOCKET` is set, a successful health write also sends systemd `READY=1` (the
   first time) and `WATCHDOG=1`. The shipped units stay `Type=simple` and set no `WatchdogSec=`.
   With the default `max_concurrent_paid_routes` of 1, one loop step runs a whole route window
   with no health write, so a systemd watchdog would kill a healthy executor in the middle of a
   route. The in-process watchdog covers the failure that was seen. An operator who runs only
   concurrent executors may opt in with a drop-in (`Type=notify`, `WatchdogSec=` above the
   longest finish step). That is not tested here.
4. The executor units set `LimitNOFILE=4096` as headroom. This is not a fix: the leak is fixed
   by item 1.

## Consequences

A control or database outage that makes health or heartbeat writes fail for about a minute
(6 × a 10 s poll) now restarts the executor instead of leaving it running unhealthy. Restarts
are rate-limited by `RestartSec=10`. A host whose unit was installed before this change needs
the new unit (or a `LimitNOFILE` drop-in) and `systemctl daemon-reload`.

A refused credential or a fenced lease does not restart the executor: it stays up and logs
`heartbeat_failed` until an operator fixes the credential, as before this change.

## Known follow-up

On 2026-12-10 a live `systemctl restart` of the leaking executor reached the unit's 90 s stop
timeout and systemd sent SIGKILL: while degraded, the executor does not exit promptly on
SIGTERM. Route children survive SIGKILL of the executor (`KillMode=process`), but prompt
SIGTERM handling while degraded is not addressed by this ADR and remains to be fixed.
