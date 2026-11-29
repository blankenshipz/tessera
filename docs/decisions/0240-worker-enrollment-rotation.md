# 0240 — Worker enrollment expiry is visible and alerted; a rejected poller backs off

## Status

Accepted for decisions 1 to 4 (implemented). The section "Proposed: automatic rotation" is a
design draft only: no code, schema or contract implements it. No schema change and no migration.

## Context

A worker credential authenticates until the earlier of its renewable `expires_at` (issued and
renewed at most 24 h ahead, owner only) and its hard bound, issue plus seven days, which no
renewal passes (`store.py`, `MAX_WORKER_CREDENTIAL_LIFETIME`). A stable executor enrollment is
renewed twice a day by a timer and must be replaced by a new enrollment before the seven days
end (`executor_enrollment.py`). Nothing reported either deadline: `/credential-health` covered
only provider management credentials, so an executor enrollment reached its hard bound with no
warning. A development poller whose credential lapsed answered every poll with a 401, retried
every poll interval forever, and its service health stayed `running`.

## Decision

1. **Expiry in credential health.** `GET /credential-health` gains `worker_enrollments`: one
   entry per registered, unretired worker of the caller's organization whose credential and
   principal are unrevoked. Each entry gives ids, the approved build identifier, region, trust
   class, `issued_at`, `expires_at`, `not_after` (issue + 7 d), the last renewal and last-seen
   times, the deciding `deadline` (`not_after` or `expires_at`) and its time, the seconds
   remaining, a reason and a severity. Never a token or hash. Severity:
   - `expired`: control refuses it now (either deadline passed, or an expiry is unreadable);
   - `critical`: the hard bound is at most 6 h away, or the renewable expiry is at most 6 h away
     before the hard bound (renewals stopped);
   - `warning`: the hard bound is at most 24 h away;
   - `ok` otherwise.
   The renewable expiry alone never warns: it is always within 24 h by construction. An expired
   entry is listed for seven days after it lapsed. Counts, the worst severity and alerts use
   every entry; only the returned `items` are capped at 200 (`total_count`, `omitted_count`),
   live `critical` and `warning` entries first, then `expired`, then `ok`.
   The read stays human or `provider_trust:read` agent only; a worker cannot read it.
2. **Operator health alerts.** `GET /operator/health` carries the same summary and raises
   `worker_enrollment_expired` (critical), `worker_enrollment_expiring_critical` (critical) or
   `worker_enrollment_expiring` (warning).
3. **One event per crossing.** `tessera serve` runs a scan at start and then every 300 s that
   records an operator audit event `worker_enrollment.expiring` (payload: ids, severity,
   deadline and its time, seconds remaining, `not_after`, `expires_at`, reason) once per
   credential, severity and deadline time, over every entry (the display cap never applies).
   The scanner remembers recorded keys in memory, so a steady state reads nothing from the
   audit table. A new crossing is checked against the audit events up to the current last
   cursor outside the write lock; then one `BEGIN IMMEDIATE` transaction re-reads the entries,
   re-checks only the events after that cursor (an index range) and inserts. No schema change. A renewal that moves the deadline and later lapses again records again. A
   listener following `GET /operator/audit` can act on it; delivering it to an outside
   notification channel is the operator's watcher, not Tessera.
4. **A rejected poller backs off and reports degraded.** When control rejects the development
   poller's own credential (`classify_control_failure == "auth"`: a 401, or a 403 that is not an
   authority-gone detail), the poller stops calling control. It waits 60 s (or the poll interval
   if longer), doubling to 900 s with jitter, then probes with one grant listing before driving
   any grant. It re-reads its credential file at once when the file is replaced (only for the
   channel it built from that file). An auth-class refusal inside a grant run may be the grant's
   own (a 403 such as "Snapshot release no longer covers this grant."), so the poller asks
   control at once with one listing: refused too, it is the credential (not counted against
   the grant; the poller backs off); accepted, it counts toward the grant's give-up bound of 5
   and nothing is reported degraded; control unreachable, neither. While rejected, the shared service loop writes
   health `state: "degraded"` with `degraded_reason: "worker_credential_rejected"`, so
   `tessera-health-check` and the deploy gate report it unhealthy. One log line is written per
   refused call, not per skipped cycle.

## Consequences

- An operator sees the replacement deadline a day ahead and the renewal gap 6 h ahead.
- Per-route worker registrations that are never retired also appear (they already raise the
  stale-heartbeat alert); retiring them clears both.
- A credential rejection no longer abandons a recovering grant.

## Proposed: automatic rotation (design draft, not implemented)


A stable executor enrollment is one long-lived worker principal per provider instance: a
project, a worker credential and a registration in a private 0700 directory holding a 0600
`worker-token` (src/tessera_control/executor_enrollment.py:1-14, 115-148). `renew` extends the
same credential in steps of just under 24 h, never past `not_after` = enrolled_at + at most
7 d (executor_enrollment.py:45, 274-278, 386-412). The module says rotation is a new
enrollment, a trust-file edit, a human reload, then revocation (executor_enrollment.py:12-13).

Control enforces the bound twice. Renewal is owner only, at most 24 h ahead, never revives an
expired or revoked credential, and never passes issue + 7 d (store.py:53, 1166-1210). Use-time
checks refuse a worker credential after issue + 7 d whatever `expires_at` says
(store.py:709-717). Issuing a credential always mints a new principal whose `token_hash` lives
on the principal row (store.py:1050-1075), and the worker registry binds one principal to one
credential (workers.py:45-46).

Provider trust lists worker principals per provider; a principal may appear under at most one
provider, and there is no write API, only the file and a human-only reload
(docs/provider-trust.md:10-30; admin.py:563-570; admin_api.py:117-120). A new principal
therefore needs a trust-file edit and a reload. That is the main obstacle to unattended
rotation. Today the doc also says "List one principal, not two" (docs/provider-trust.md:161).

A lease's `hard_expires_at` is min(grant, credential, task) (execution.py:1478) and lease
renewal never passes it (execution.py:1574-1587). A route therefore cannot outlive the
credential that leased it, and the executor's own credential cancels its own route (ADR 0075).
A worker in lifecycle `draining` gets no new lease authority (workers.py:51-52, 413-424).
This ADR makes a rejected credential put the poller into back-off and report
degraded (decision 4 above). /credential-health gains a
`worker_enrollments` view: warning at <=24 h, critical at <=6 h to the hard bound (decision 1 above).

### Options considered

**A. In-place token rotation on the same principal, fresh 7-day window.** Keeps the trust
entry unchanged, so no reload. It needs a schema change (token hash moves from principal to
credential, several credentials per principal) and it makes a principal effectively eternal:
the 7-day bound would then bound a token, not a trust decision. Anyone holding the owner
header could extend a trusted identity forever with no human seeing the trust file. Rejected:
it weakens the meaning of the bound and the trust file's role as the human decision.

**B. Overlap rotation.** Enroll a successor at least 48 h before `not_after`, add the
successor beside the old principal in the trust entry, reload, drain the old principal,
switch the token file atomically, revoke the old enrollment after its in-flight leases end.
No schema change to credentials. Needs a human trust edit and reload inside the window, or a
pre-approved successor rule (below). Recommended.

**C. Manual only, with alerts.** Lowest risk and no new authority. An absent operator means
the executor stops at the cap and routes started late in the window get short leases. Kept as
the fallback: B must degrade to C, never to something weaker.

### Recommended design (B, owner-driven, human trust approval)

1. **Prepare (owner tool, timer).** At `not_after - 72 h` the owner-run tool (same service user
   as tessera-executor-renew, deploy/executor/tessera-executor-renew.service) enrolls a
   successor into the same project (`existing_project_id`, ADR 0056) in a new 0700 directory,
   same provider, region and lifetime. It writes `successor_of: <old credential_id>` into the
   new record and `successor_dir` into a pending marker beside the old one. Authority: local
   owner header only (store.py:1050). No agent credential can issue or renew.
2. **Trust approval (human).** The tool prints the exact merged trust entry (old and new
   principal under the same provider) and stops. A human edits the file and calls reload
   (human only, admin.py:569). Default: no automation writes the trust file.
3. **Optional pre-approved rule (fail-closed).** A trust entry may carry
   `rotation: {"successor_of": [<principal>], "max_overlap_hours": 72}`, written by a human.
   Control would then admit a successor principal only if all hold, checked in the same
   transaction as admission: its credential has `successor_of` naming a listed, unrevoked
   principal's credential; same org, project, provider and region; issued by the local owner;
   issued within the predecessor's last 72 h; at most one successor per predecessor; one
   generation only (a successor's successor needs a fresh human edit). Any mismatch, a second successor, or a malformed rule admits `public` only.
   The rule never widens `data_classes`. Each admission records the rule and file digest in
   the receipt. A human must re-list the current principal by name each generation.
4. **Verify.** The tool waits until the successor is ready in the registry and the
   recorded trust setting admits it for the same classes as the old one. Until then nothing
   changes on the old enrollment.
5. **Drain.** The owner sets the old worker `draining` (workers.py:84). New leases go to the
   successor only; old leases keep running.
6. **Switch.** Write the new token to `worker-token.new` (0600) in the running executor's
   configured path, fsync, `rename` over `worker-token`, fsync the directory. The poller already
   re-reads its credential file after a rejection; it should also re-read on a marker change.
   Alternative: point config at the successor directory and restart once idle.
7. **Retire.** After the old principal has no live lease (or at its `hard_expires_at`), the
   tool revokes the old enrollment (executor_enrollment.py:415-427), retires the registration,
   and prints the trust-file edit that removes the old principal. A human applies it and reloads.

**In-flight leases and routes.** Never moved or re-signed. Each lease stays bound to its own
credential and ends by its own `hard_expires_at` (execution.py:1478). Rotation starts 72 h
early so a route admitted before the drain has time to finish. A route that would outlive the
old cap is not started on the old principal. Revocation waits for leases to end; it is not used
to stop running work. ADR 0075 cancel stays with the credential that dispatched the route.

**Crash and idempotency points.** Step 1 reuses the journaled enroll and `same_enrollment`
(executor_enrollment.py:359-383); the token file is written before any request. A crash after
step 1 leaves a marker; the next run resumes, never enrolls a second successor. Steps 5 and 7
are idempotent (draining twice, revoke of a revoked record returns it, :418-419). Step 6 is
atomic rename; a crash leaves either token whole. State-change, event and idempotency writes
stay in one transaction with tenant checks at control.

**Failure modes and alerts.** Each surfaces in /credential-health and the tool's exit code:
successor not yet trusted (a new rotation finding, raised before the existing 24 h/6 h
cap severities); successor not ready; old
principal still holds leases near the cap; trust reload refused (`provider_trust.reload_refused`);
pre-approved rule mismatch (admitted `public` only, named reason); token switch failed; poller
degraded with `worker_credential_rejected`. If no step completes, the result is option C: the
old enrollment stops at the cap and the executor exits 2, as today (docs/provider-trust.md:164-167).

### Required tests

- Successor enrollment is owner only; an agent or worker credential is refused before issue.
- Renewal and use-time bounds unchanged: no credential authenticates past issue + 7 d.
- Without a trust edit the successor receives `public` only; reload stays human only.
- Pre-approved rule: each mismatch (org, project, provider, region, issuer, age, second
  successor, revoked predecessor, malformed rule) admits `public` only; receipt names the basis.
- Draining blocks new leases on the old principal; existing leases renew up to their own
  `hard_expires_at` and no further.
- Crash at each step then rerun: exactly one successor, no orphaned trust, no double revoke.
- Atomic token switch: a reader never sees a partial file; mode stays 0600, dir 0700.
- Provider-disabled paths still report truthfully; no faked provider status or receipts.

### Non-goals

- No change to the 7-day bound, the 24 h renewal step or owner-only renewal.
- No trust-file write API and no agent authority over trust, enrollment or revocation.
- No in-place token rotation on a principal (option A).
- No migration of running leases or routes between principals.
- No provider-side attestation that a principal runs where it claims.
