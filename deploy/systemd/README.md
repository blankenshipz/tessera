# Example systemd units

Example units for the long-running Tessera services. Every path here is a
generic placeholder: `/etc/tessera` (configuration), `/var/lib/tessera` (state),
`/opt/tessera/.venv` (virtualenv with Tessera installed) and a dedicated
`tessera` user. Adjust them for your host. Nothing here contains a secret.

| Unit | Runs |
| --- | --- |
| `tessera-development-poll.service` | `python -m tessera_worker.cli development-poll` (same as `tessera-worker development-poll`) |
| `tessera-salad-executor.service` | `python -m tessera_control.campaign_salad_executor` |
| `tessera-salad-guardian.service` | `python -m tessera_control.salad_safety_service --run` |
| `tessera-submit-runner.service` | `tessera-submit-runner`: submits owner-approved campaign records on a schedule (in the target, started only on an admitted host) |
| `tessera-reasoning.service` | not here: it lives in `deploy/remote-agent-platform/` (manual start only, admission marker required, no `[Install]`) |
| `tessera-stuck-loop.service` | `tessera-stuck-loop`: offers stuck-campaign findings to a standing loop; reads findings only unless `ack_on_offer` is on (disabled by default, manual start, not in the target) |
| `tessera-research-review-runner.service` | `python -m tessera_control.research_review_runner`: runs queued research review jobs (plan, dataset and technique scouting, pre-gate review; never code review) through the model-spend ledger (manual start, admission marker required, not in the target) |
| `tessera-salad-executor@.service`, `tessera-salad-guardian@.service` | one more executor/guardian pair per instance (see "Several executor/guardian pairs") |
| `tessera.target` | groups the four services |
| `tessera-health-check@.service` + `tessera-health-check-*.timer` | optional report-only probes, one timer per service and one template timer each for guardian and executor pairs ([health and alerts](../../docs/operations/health-and-alerts.md)) |
| `tessera-alert-delivery.service` + `tessera-alert-delivery.timer` | `python -m tessera_control.alert_delivery`: every 5 minutes, sends new and cleared health alerts to your webhook or command (off by default: needs a config file, not in the target) |
| `tessera-probe-failed@.service`, `tessera-probe-passed@.service`, `self-heal.conf.example` | optional bounded restart after repeated failed probes; never the guardian or executor (not installed by default) |
| `tessera-renew-agents.service` + `tessera-renew-agents.timer` | `tessera agent renew-host AGENT`: every 8 h, renews the agent credential of the principal bound to a live agent's name in place, at most 24 h ahead and never past seven days after issue ([ADR 0337](../../docs/decisions/0337-host-bound-agent-credential-renewal.md)); owner header via `LoadCredential=`, prints ids and the expiry only; references in `/etc/tessera/renew-agents.env` |
| `tessera-renew-connector.service` + `tessera-renew-connector.timer` | the same command every 8 h, and minutes after the timer starts, for a connector (an MCP client or gateway with an agent credential of its own), under a name you bind to its principal; references in `/etc/tessera/renew-connector.env` ([renewal margin](../../docs/credential-health.md#schedule-renewals-with-a-margin)) |
| `tessera-stage-output-placement.service` + `tessera-stage-output-placement.timer` | `tessera storage placement-run`: hourly, one bounded run that copies succeeded stage outputs to the private `artifact_large` bucket profile and reads them back (admission marker `/etc/tessera/stage-output-placement.admitted` required, not in the target). Do not admit it on a live host before retention reads backup format 3 ([platform storage](../../docs/platform-storage.md#scheduled-stage-output-placement)) |

The executor and guardian are also installed as the console scripts
`tessera-salad-executor` and `tessera-salad-guardian` (the guardian still needs
`--run`); the units use `python -m` so they pin the virtualenv interpreter. macOS
hosts can use the launchd templates in `deploy/launchd/` (the poller has
`deploy/worker/dev.tessera.worker.plist`). The services do not read these paths themselves: each
`--config` file is a JSON settings file that you write (see
`docs/campaign-providers.md`, `docs/salad-safety-service.md` and
`docs/worker-deployment.md` for the fields), and credentials are separate
owner-only files that the config names by path.

## Spending money

The Salad units spend money only when you supply Salad profiles, credentials
and an approved campaign. Without them the executor refuses setup (exit 2) and
the guardian prints an `unavailable` state and exits 2 for a refused configuration;
neither is restarted on that exit code. Review the spend-safety documents before
enabling them. The guardian
(`--run` is required; without it the program prints `disabled` and exits 0)
should be running before the executor.

## Provider address family

Provider HTTPS connects race IPv6 and IPv4 inside each request's deadline
([ADR 0229](../../docs/decisions/0229-provider-connect-address-family.md)), so a
host where one family hangs needs no resolver change. To pin a preference, set
`Environment=TESSERA_PROVIDER_ADDRESS_FAMILY=prefer_ipv4` (or `ipv4_only`,
`ipv6_only`; default `auto`) in a drop-in for control, the Salad executor and the
Salad guardian. The guardian refuses to start on an unknown value.

## Executor open files and watchdog

The executor units set `LimitNOFILE=4096` (the default soft limit is 1024). The executor also
ends itself with exit code 1 when it can no longer work: after
`watchdog_max_consecutive_failures` (default 6) failed health writes in a row, or as many failed
registry heartbeats in a row, and at once when it runs out of file descriptors
([ADR 0283](../../docs/decisions/0283-executor-descriptor-leak-and-watchdog.md)). It first logs
one line with `"action": "watchdog_exit"` and the reason. `Restart=on-failure` restarts it.
`RestartPreventExitStatus=2` still applies only to a refused configuration. Route children keep
running (`KillMode=process`), and the restarted executor adopts them. A heartbeat that gave up
on a busy database lock does not count. The units set no `WatchdogSec=`, because with the default
`max_concurrent_paid_routes` of 1 one loop step runs a whole route without a health write. A
host whose unit was installed before this change needs the new unit file (or a drop-in with
`LimitNOFILE=4096`) and `systemctl daemon-reload`.

## Executor memory

`tessera-salad-executor.service` bounds its cgroup with `MemoryMax=1G` and `MemorySwapMax=256M`:
at most 1 GiB of RAM and 256 MiB of swap ([ADR 0282](../../docs/decisions/0282-executor-streamed-output-upload.md)).
The cgroup holds the executor and every route's live-check child, because `KillMode=process`
keeps children in the unit. The executor never needs more than one output file of at most
16 MiB in memory for an upload. The default leaves headroom for four concurrent routes, but it
is a judgment, not a measurement of your host.

**More than four routes:** `MemoryMax=1G` was not sized for that, because every further route adds
a live-check child to this cgroup. Raise the width in steps, read the peaks below after each step,
and raise `MemoryMax` in a drop-in before they come near it. Above four, the control database must
also be in WAL mode and the executor and guardian must share their request count: follow
[Running more than four Salad routes](../../docs/operations/salad-width.md).

After a deploy, check what the unit really uses:

```sh
systemctl show -p MemoryCurrent,MemoryPeak,MemorySwapCurrent,MemorySwapPeak tessera-salad-executor.service
```

`MemoryPeak` also counts reclaimable file cache. If the peaks come near the bound, raise it only
in a drop-in (`systemctl edit tessera-salad-executor.service`), for example:

```ini
[Service]
MemoryMax=1536M
MemorySwapMax=512M
```

`MemoryMax=infinity` and `MemorySwapMax=infinity` remove the bound.

The unit deliberately sets no `MemoryHigh=`. Above `MemoryHigh` the kernel throttles every
process in the cgroup. That includes the live-check children, which send the guardian's
heartbeats at most 10 s apart. A throttled child could miss the guardian's silence bound, and
the guardian would then stop a paid group that was running fine. If you add `MemoryHigh=` in a
drop-in, keep it well below `MemoryMax` and watch for `heartbeat_silence` stops.

The swap bound is what makes the cap real. Without `MemorySwapMax=`, memory over `MemoryMax`
goes to swap without limit: the live executor once reached about 2.2 GB of swap. A small
allowance (256 MiB) still lets the kernel move idle pages out rather than kill at once.
`MemorySwapMax=0` makes the 1 GiB a strict RAM-only bound, at the price of an earlier kill.

When the unit reaches the bound, the kernel first drops file cache and uses the swap allowance.
If that is not enough, it OOM-kills the largest process in the unit; `OOMPolicy=continue` keeps
the rest of the unit running. What happens next depends on which process was killed:

- If the executor is killed, `Restart=on-failure` starts it again after 10 s. On start it
  re-adopts each still-running live-check child from its marker and waits for it, without
  relaunching it (ADR 0242). For a route whose receipt is on disk but whose outputs were not
  yet recorded, it re-runs the import and upload. Every upload step is idempotent (the same
  request and key as before replays), so no file is stored twice. A route with neither a child
  nor a receipt is reported lost only after two terminal guardian reads 120 s apart. It is then
  retried as `infra_salad_executor_lost` if no output was retained; otherwise it is held for an
  operator (fail closed).
- If a route's live-check child is killed, that route's run is lost. The executor sees the
  child exit without a receipt and reports `live_check_no_receipt`. Control keeps the attempt
  executing, and the runner decides from the route's claims: unclaimed, or the existing wait
  and then `unknown`.

  The kernel picks the largest process. The executor stays small now that uploads are bounded,
  so a child that grew is the likely victim. Making the executor the preferred victim
  (`oom_score_adj`) was considered and not done: if a child were the one growing, the executor
  would be killed again after every restart while the child kept growing.
- Either way, the guardian is a separate service with its own memory. It keeps custody, and it
  stops the provider group on its own heartbeat-silence, deadline and budget rules, whatever
  happens to the executor.

## Install

1. Create a dedicated user: `useradd --system --home-dir /var/lib/tessera tessera`.
   The poller drives the host Docker daemon (root-equivalent); the unit adds the
   `docker` group, so keep the user dedicated.
2. Install Tessera into `/opt/tessera/.venv` and copy `tessera-health-check`
   to `/opt/tessera/deploy/systemd/` if you use the probes. The probe runs on the system Python
   (`/usr/bin/python3 -I`), not on the virtual environment. On an upgrade, copy the script
   together with `tessera-health-check@.service`: the unit passes `--unit`, which an older
   script refuses with exit 2.
3. Create `/etc/tessera/*.json` configs and credential files, owner `tessera`,
   mode `0600` (the services refuse group/world-readable private files).
   Optional `/etc/tessera/<name>.env` files (`development-poll`,
   `salad-executor`, `salad-guardian`; also `0600`) may hold non-secret
   environment; the leading `-` in `EnvironmentFile=-` makes them optional.
   Prefer `LoadCredential=` over environment variables for anything sensitive.
4. Copy the `.service`, `.timer` and `.target` files to `/etc/systemd/system/`,
   and the directory `tessera-health-check@approver.service.d` if you probe the approver,
   then `systemctl daemon-reload`.
5. `systemctl enable --now tessera.target`. To run only part of it, start the
   individual services instead.

## Health and restarts

`development-poll`, the executor and the guardian accept `--health-file`; the units write it
to `/var/lib/tessera/health/<name>.json` (schema `tessera.service-health.v1`,
fields `state`, `last_loop_at`, `loops`, `consecutive_errors`). The file is
written between steps, never during one, so a long Salad route step leaves it
stale. The probe is therefore report-only: it exits 1 when the state is not `running` (for
example `degraded`, with a `degraded_reason` such as `worker_credential_rejected`, ADR 0240) or
the file is too old. A failed probe appears in `systemctl --failed`; it never restarts a service.

The accepted age is set per unit: 120 seconds for the guardian (single and pairs) and the
approver, 3600 for the others. To change one, put `TESSERA_HEALTH_MAX_AGE_SECONDS=7200` in
`/etc/tessera/health-check/<name>.env`; keep it above the service's longest step plus one poll
interval. Enable the timers of the services you run, for example:

```sh
systemctl enable --now tessera-health-check-control.timer \
  tessera-health-check-salad-guardian.timer tessera-health-check-salad-guardian@pair-a.timer
```

Not every service writes a health file; [health and alerts](../../docs/operations/health-and-alerts.md)
lists what each probe really checks.

**Hosts installed from `deploy/remote-agent-platform/`** have one user per service and no `tessera`
user, but the probe and alert units run as `tessera`. Create that user or change it in a drop-in;
only the approver's probe has a shipped drop-in (`User=tessera-approver`). The alert-delivery unit
also needs that host's Python path, `/opt/tessera/venv`. See
[users on a remote-agent-platform host](../../docs/operations/health-and-alerts.md#users-on-a-remote-agent-platform-host).

The guardian must run with `--health-file` (both guardian units pass it and create
`/var/lib/tessera/health` through `StateDirectory=`); without it nothing records its pass gaps.
Control reads that file for `GET /operator/health` (owner only): put
`{"path": "/var/lib/tessera/health/salad-guardian.json", "max_age_seconds": 120}` in
`guardian-health.json` inside the control state directory. The `guardian` section then reports
`status`, `max_pass_gap_seconds`, `passes_over_gap`, `frame_ticks_over_bound`, `open_frames` and
the file age. A missing, stale, unreadable or malformed file is reported as such with a critical
`guardian_health_unavailable` alert, never as healthy. With no config the status is
`not_configured` and health raises the warning `service_health_unconfigured`; a host that runs no
guardian silences it with `"salad-guardian": false` in `service-health.json`.

The guardian writes its file from its serve loop at most every 5 seconds, so a
stale file means a stuck loop. Its authenticated endpoint (see
`docs/salad-safety-service.md`) remains the check of record; `Restart=on-failure`
covers crashes. Exit code 2 means the operator's own configuration was refused
and is not retried (`RestartPreventExitStatus=2`); every other fatal error
(including a JWKS fetch that failed at boot) exits 1 and is restarted.

## Several executor/guardian pairs (ADR 0280)

`tessera-salad-executor@.service` and `tessera-salad-guardian@.service` are templates for more
pairs on the same Salad organization; the instance name is the pair name (`pair-a`, ...). Each
reads `/etc/tessera/pairs/<pair>/salad-executor.json` and `.../salad-guardian.json` (optional
`.env` files beside them), works in `/var/lib/tessera/pairs/<pair>/{executor,guardian}` and writes
`/var/lib/tessera/health/salad-{executor,guardian}-<pair>.json`. The executor instance starts
after its own guardian instance. Hardening, restart and kill rules are the single units'; the
single `tessera-salad-executor.service` and `tessera-salad-guardian.service` are unchanged and
can stay as the first pair.

To add a pair through the usual deploy path:

1. Enroll its executor: `scripts/executor_enrollment.py enroll --provider salad
   --existing-project PROJECT_ID --executor-dir NEW ...` (the owner only), then list the printed
   `worker_principal_id` under `salad` in the provider trust file and reload
   (`docs/provider-trust.md`, Stable executor).
2. Give the pair its own Salad profiles naming that `worker_principal_id` (a profile belongs to
   exactly one worker, so a stage runs on the pair whose profile it names).
3. Write the guardian config with its own `state_directory` (for example
   `/var/lib/tessera/pairs/<pair>/guardian`), `listen_port`, `unix_socket`, admin token, TLS
   files, a unique `group_label` and its own `total_cap_cents`; the executor config names that
   guardian's socket and its own `state_dir`, `work_directory` and worker credential.
4. Add a guardian-read config for the new guardian and list every guardian's file in the
   providers file's `salad_guardian_reads` (upgrade every guardian first).
5. Run `tessera deploy-check` with one `--executor-args`/`--guardian-args` per pair and
   `--serve-args`: it refuses missing or repeated labels, guardian caps that sum above the
   program budget, and widths where control exceeds the summed executors or guardians.
6. `systemctl enable --now tessera-salad-guardian@<pair>.service
   tessera-salad-executor@<pair>.service`.

## Submit runner (starts with the target, only if admitted)

`tessera-submit-runner.service` runs the campaign-submit action of the agent
loop ([ADR 0143](../../docs/decisions/0143-agent-loop-submits-owner-approved-campaigns.md))
on a schedule. It only turns records a person already approved into campaigns;
it runs no model and never approves anything. It is wanted by
`tessera.target`, so enabling the target starts it, but only on a host whose
operator created the admission marker below (without it systemd skips the
start). Its settings:

- Admission: it starts only if the marker `/etc/tessera/submit-runner.admitted`
  exists (`ConditionPathExists=`; without it systemd skips the start).
- Credential: the agent token file is passed with `LoadCredential=` and the unit
  gives the program only its path (`TESSERA_AGENT_TOKEN_FILE`). The other
  `Environment=` lines (`TESSERA_CONTROL_URL`, `TESSERA_PROJECT_ID`,
  `TESSERA_AGENT_DESTINATION`) are non-secret references; edit them for your
  host. The program refuses to start if `ANTHROPIC_API_KEY` is set.
- Writes: only `/var/lib/tessera/submit-runner` (the append-only journal of
  receipts). `StateDirectory=tessera/submit-runner` makes systemd create that
  directory (mode 0700) and nothing else under `/var/lib/tessera` is writable.
  The kill-switch marker `/etc/tessera/submit-runner.kill` is only read, so
  `/etc/tessera` must exist.
- Exit 0 means stopped, 2 a configuration refusal and 3 halted; the unit does
  not restart on 2 or 3.

Control must also run with `tessera serve --agent-submissions`; otherwise every
submit is refused `feature_disabled`.

Admit and start: `touch /etc/tessera/submit-runner.admitted`, then
`systemctl start tessera-submit-runner.service` (or restart the target; after
that it starts with the target). Control is started with
`tessera serve --agent-submissions --agent-submission-kill-switch /etc/tessera/submit-runner.kill`.

Stop new submissions at once: `touch /etc/tessera/submit-runner.kill`. While
the marker exists (or its state is ambiguous, for example its parent directory
is missing) the runner pauses without exiting and calls neither the action nor
the control plane; it resumes by itself when the marker is removed. It exits 0
only on a stop request (SIGTERM) and halts with exit 3 after repeated failed
ticks.
Campaigns that were already submitted keep running and are untouched. To stop
the process: `systemctl stop tessera-submit-runner.service`; to withdraw
admission, remove the marker file.

## Stage watcher (on in the poller)

`tessera-development-poll.service` starts the poller with `--stage-watcher
--stage-watcher-kill-switch /var/lib/tessera/stage-watch.kill`
([ADR 0111](../../docs/decisions/0111-stage-watcher-decision-requests-and-remote-wiring.md)).
The watcher only observes and reports (it never stops, retries or approves). It
runs while the kill-switch marker is absent; `touch /var/lib/tessera/stage-watch.kill`
turns it off at once, and a poller started without a marker path refuses to run
the watcher (it fails closed). Remove both flags from `ExecStart` to disable it.

## Credential health

`GET /credential-health` and the `credentials` section of `/operator/health` report
`unknown` until control is started with `tessera serve --salad-credential-directory DIR`
(the absolute, owner-only directory that holds the Salad management credentials; it
reads their metadata, never the secret). Add the flag to the `serve` command you run.

## Stuck-loop runner (manual start)

`tessera-stuck-loop.service` runs a standing agent loop whose only work source
is the stuck-campaign findings
([ADR 0132](../../docs/decisions/0132-stuck-loop-runner.md)). It runs no model
and only reads findings unless the policy enables `ack_on_offer`, in which case it
also acknowledges an offered finding (a write that needs the `campaign:cancel`
scope). It offers at most one new open finding per tick and appends a
`stuck_offered` receipt for it to its journal (with `tick`, `backoff`, `halted`
and `runner_*` lines). Options: `--policy`, `--journal`, `--ledger`,
`--kill-switch` (required; without it the program exits 2), `--interval-seconds`,
`--once` and `--max-ticks`. It never resumes, cancels, approves, submits or changes settings.
It is not part of `tessera.target` and has no `[Install]` section, so
`systemctl enable` does nothing for it. Three gates keep it disabled by
default:

- Policy: `/etc/tessera/stuck-loop.json` (owner-only, strict JSON) must set
  `"enabled": true`; otherwise the program prints `disabled` and exits 0.
- Admission: it starts only if the marker `/etc/tessera/stuck-loop.admitted`
  exists (`ConditionPathExists=`).
- Kill switch: while `/etc/tessera/stuck-loop.kill` exists (or its state is
  ambiguous, for example `/etc/tessera` is missing) it pauses and offers
  nothing.

The credential file (`/etc/tessera/credentials/stuck-loop-agent-token`, passed
with `LoadCredential=`) must be enrolled with `campaign:read` only, plus
`campaign:cancel` only when the policy sets `ack_on_offer` to true (the
acknowledgement endpoint uses that scope; `ack_on_offer` defaults to false).
The program refuses to start if `ANTHROPIC_API_KEY` is set (exit 2); exit 3
means halted after repeated failures, and the unit restarts on neither. It
writes only `/var/lib/tessera/stuck-loop` (journal and ledger).

Admit and start: write the policy, `touch /etc/tessera/stuck-loop.admitted`,
then `systemctl start tessera-stuck-loop.service`. Pause at once:
`touch /etc/tessera/stuck-loop.kill`; remove it to resume. Withdraw: stop the
service and remove the admission marker. Raising a cap or approval stays a
human edit of the policy.

### Recovering from exit 3 or an uncertain offer

Stop the service first (recovery refuses with exit 2 while the loop holds the
ledger lock). Then run the same program with the same `--policy`, `--journal`,
`--ledger` and `--kill-switch`, plus one of:

- `--reset` clears the halt and the failure count after you have fixed the cause.
- `--resolve ITEM_ID --outcome succeeded` closes an uncertain offer for good
  (you checked that the acknowledgement landed); `--outcome not_started` makes it
  retryable once (you checked that it did not).

Each prints one line, exits 0, makes no call and needs no network, and appends
an `operator_reset` or `uncertain_resolved` line to the journal. The per-finding
ledger rows are kept, so an offered finding is never offered again. Do not
delete the ledger: that would forget what was already offered.

## Research review runner (manual start)

`tessera-research-review-runner.service` claims queued research review jobs of
the kinds `plan_review`, `dataset_scout`, `technique_scout` and
`pre_gate_review` (never `code_review`, which has its own runner), makes one
model call per job and records the findings. It runs on the control host as
the control service's user, because it reads each job's verified input content
from the control state directory. It is not part of `tessera.target` and has no
`[Install]` section. Gates:

- Admission: it starts only if `/etc/tessera/research-review-runner.admitted`
  exists (`ConditionPathExists=`).
- Kill switch: while `/etc/tessera/research-review-runner.kill` exists it claims
  nothing.
- Operator policy (`--policy module:attribute`, required) is re-checked at
  launch; prompts must be pinned: a job's `prompt_digest` must be the sha256 of
  a file in `--prompts-dir`, or the job is `not_started` (`prompt_not_pinned`).
- Spend: every call reserves the job's `budget_cents` in the model-spend ledger
  first, so the project's per-call and daily limits refuse it (no limit set is a
  refusal); the actual cost is settled with the receipt digest.

The agent credential (`/etc/tessera/credentials/research-review-runner-agent-token`)
must be enrolled with exactly `review:read`, `review:findings` and
`model_spend:record`, for a different person than the job submitters (or run
with `--review-single-owner` to match `tessera serve --review-single-owner`).
The model key file is named `anthropic-api-key` and is read only by the model
client. The program refuses to start (exit 2) without a policy, a valid model
profile, both credentials, or when an API-key environment variable is set. It
writes the control state (through the store) and
`/var/lib/tessera/research-review-runner` (journal and receipts).
