# Service health and alerts

Tessera has three separate layers, and you can use each without the others:

1. **Probes**: systemd timers on the service host. A failed one shows in `systemctl --failed`.
2. **Health view**: control reads health files and shows alerts in `GET /operator/health` (owner
   only) and `tessera status`.
3. **Alert delivery**: a separate job sends new and cleared alerts to you. Off by default.

Nothing here is enabled by installing the files.

## Probe timers

Every probe runs every 5 minutes, starting 10 minutes after boot. It only reports.

| Timer | Checks | Accepted age |
|---|---|---|
| `tessera-health-check-salad-guardian.timer` | health file | **120 s** |
| `tessera-health-check-salad-guardian@PAIR.timer` | that pair's health file | **120 s** |
| `tessera-health-check-salad-executor.timer` | health file | 3600 s |
| `tessera-health-check-salad-executor@PAIR.timer` | that pair's health file | 3600 s |
| `tessera-health-check-development-poll.timer` | health file | 3600 s |
| `tessera-health-check-approver.timer` | the approver's own `health.json` | 120 s |
| `tessera-health-check-control.timer` | `GET /health/ready` answers 200 | none |
| `tessera-health-check-agents.timer` | process only | none |
| `tessera-health-check-reasoning.timer` | process only; a finished run is healthy | none |
| `tessera-health-check-a2a-peer.timer` | process only | none |
| `tessera-health-check-research-review-runner.timer` | process only | none |
| `tessera-health-check-submit-runner.timer` | process only | none |
| `tessera-health-check-stuck-loop.timer` | process only | none |

**"Process only" is weaker.** Those services write no health file today. The probe asks systemd
whether the process is up, so it finds a crashed or stopped service but **not one that hangs**.

Enable only the timers of services you run; a stopped service fails its probe. For a pair, use the
pair's name, as in `tessera-salad-guardian@pair-a.service`.

For a pair whose source you set to `unit`, the probe asks systemd about the pair's own unit,
`tessera-salad-guardian@PAIR.service` or `tessera-salad-executor@PAIR.service`.

### Users on a remote-agent-platform host

The probe needs only `/usr/bin/python3` and the script
`/opt/tessera/deploy/systemd/tessera-health-check`. It works whether Tessera is installed in
`/opt/tessera/.venv` (`deploy/systemd`) or `/opt/tessera/venv` (`deploy/remote-agent-platform`).

The user does differ. `tessera-health-check@.service` runs as `tessera`, and
[`deploy/remote-agent-platform/`](../../deploy/remote-agent-platform/README.md) does not create
that user: each service there has its own (`tessera-control`, `tessera-agents`,
`tessera-approver`, `tessera-reasoning`, `tessera-a2a`). Without a `tessera` user, systemd cannot
start the probe, and it fails with status `217/USER` whatever the state of the service.

| Probe | User it needs | What to do on such a host |
|---|---|---|
| `control`, `agents`, `reasoning`, `a2a-peer` | any; it reads no private file | create the user, as below |
| `approver` | `tessera-approver`, because the file is in that user's `0700` directory | install the shipped drop-in `tessera-health-check@approver.service.d/user.conf` |

```sh
sudo useradd --system --no-create-home --shell /usr/sbin/nologin tessera
```

This user needs no access to any service's state. To use an existing user instead, set `User=`
and `Group=` in a drop-in for that one probe, as the approver's does.

If a service later writes a health file in its own `0700` directory, its probe needs the same kind
of drop-in.

`tessera-alert-delivery.service` also runs as `tessera`. Unlike the probe it imports Tessera, so it
needs the virtual environment. On such a host add this drop-in, as
`/etc/systemd/system/tessera-alert-delivery.service.d/venv.conf`:

```ini
[Service]
ExecStart=
ExecStart=/opt/tessera/venv/bin/python -m tessera_control.alert_delivery --config /etc/tessera/alert-delivery.json --owner-header %d/owner-header
```

### Change one probe

Write `/etc/tessera/health-check/NAME.env`. For a pair, `NAME` is `salad-guardian-PAIR`.

| Variable | Meaning |
|---|---|
| `TESSERA_HEALTH_MAX_AGE_SECONDS` | oldest accepted health file, up to 86400 |
| `TESSERA_HEALTH_SOURCE` | `file`, `http` or `unit` (process only) |
| `TESSERA_HEALTH_FILE` | absolute path, for `file` |
| `TESSERA_HEALTH_URL` | an `http` URL on this host, for `http`; control's default port is 8765 |

Keep the age above the longest single step plus one poll interval. An invalid value fails the
probe with exit 2. When a service starts writing a `tessera.service-health.v1` file, set its
source to `file`.

## Tell control which services run

Control reads health files only from paths you give it, in `service-health.json` in its state
directory:

```json
{
  "services": {
    "approver": {"path": "/var/lib/tessera-approver/health.json", "max_age_seconds": 120},
    "agents": false,
    "reasoning": false,
    "a2a-peer": false
  }
}
```

- `false` means "not run here" and silences the service.
- A service you leave out raises a warning.
- `max_age_seconds` defaults to 120 for `approver` and 3600 for the others, as in the probes.
- An unknown service name makes the whole file invalid, so a typo cannot pass silently.

The guardian keeps its own `guardian-health.json`
([setup](../../deploy/systemd/README.md#health-and-restarts)). Both must be regular files: a
symbolic link is refused and reported as invalid. On a host with no guardian, add
`"salad-guardian": false` here.

Two limits today:

- **Only the approver writes a file that this view can read.** If you give a path for `agents`,
  `reasoning` or `a2a-peer`, the alert stands until the service writes one. Set them to `false`
  and use their probe timers.
- **Control's user must be able to read the file.** With the example units, the approver's file is
  private to `tessera-approver`, so control reports `unreadable`. Use this entry only where both
  run as the same user. Elsewhere set `"approver": false` and use its probe timer.

### Known gaps

This work did not change the agent services. Two gaps remain until a future
release changes them:

- **`agents`, `reasoning` and `a2a-peer` do not yet emit `tessera.service-health.v1` files.**
  `agent_host_stale`, `reasoning_stale` and `a2a_peer_stale` cannot report real liveness until
  they do. Today only their process-only probes watch them, and those do not find a hang.
- **Control cannot read the approver's file across users.** `delegated_approver.py` writes
  `health.json` with mode `0600` in a `0700` directory owned by `tessera-approver`. A control
  service running as `tessera-control` therefore reports `unreadable`, and `approver_stale` stays
  critical, until a follow-up adds shared-group permissions to both the directory and the file.
  The approver's own probe is not affected.

### Alert codes

| Code | Subject | Severity |
|---|---|---|
| `agent_host_stale` | `agents` | see below |
| `approver_stale` | `approver` | see below |
| `reasoning_stale` | `reasoning` | see below |
| `a2a_peer_stale` | `a2a-peer` | see below |
| `service_health_unconfigured` | the service, or `agent-services` with no file | `warning`; `critical` if the entry or file is invalid |

A `*_stale` alert means "not known to be working", and its `status` says why:

- `critical` for `stale`, `missing`, `unreadable` or `malformed`.
- `warning` for `not_running`: the file is fresh but the service says it is degraded, paused or
  stopped.

After an upgrade, an installation without these files shows two new warnings, one for the
guardian and one for the agent services. Write `service-health.json` to clear them.

## Refused disk-pressure prune

`disk_pressure_prune_refused` means disk space is short and no backup could safely be removed. It
starts as a warning and becomes `critical` when either is true:

- free space on the backup filesystem is below `disk_warn_free_bytes` in the retention policy
  (default 5 GiB), shown as `reason: free_space_below_warn`;
- the same refusal was counted 6 times or more, shown as `reason: repeated_refusals`. Set another
  number with `TESSERA_DISK_PRESSURE_CRITICAL_REPEATS` in control's environment. Repeats are
  counted over at most 24 hours, so a number above the retention runs in a day never triggers.

See [recovery](../recovery.md) for how to free space.

## Alert delivery

`python -m tessera_control.alert_delivery` runs once: it reads health, compares it with the last
delivered state, and sends one message if something changed. Control makes no outgoing call.

1. Write `/etc/tessera/alert-delivery.json`, writable only by root or the service user:

   ```json
   {
     "enabled": true,
     "control_url": "http://localhost:8765",
     "state_file": "/var/lib/tessera/alert-delivery/state.json",
     "webhook_url_file": "/etc/tessera/credentials/alert-webhook-url"
   }
   ```

2. Put the webhook address in the named file, owner `tessera`, mode `0600`. It must be `https`;
   plain `http` is accepted only for this host.
3. Check what would be sent (this sends and records nothing):

   ```sh
   sudo -u tessera /opt/tessera/.venv/bin/python -m tessera_control.alert_delivery \
     --config /etc/tessera/alert-delivery.json \
     --owner-header /path/to/owner.header --dry-run
   ```

4. `systemctl enable --now tessera-alert-delivery.timer`. The unit reads the owner header from
   `/etc/tessera/credentials/owner.header`.

Instead of `webhook_url_file` you can name an environment variable with `webhook_url_env`. The unit
reads variables from the optional file `/etc/tessera/alert-delivery.env`; make it owner `root`,
mode `0600`. For `"webhook_url_env": "TESSERA_ALERT_WEBHOOK"` it holds one line:

```sh
TESSERA_ALERT_WEBHOOK=https://hooks.example.com/your-path
```

You can also name a program with `"command": ["/usr/local/bin/notify"]`. The program gets the JSON message on standard
input, runs without a shell and must exit 0. Give exactly one of the three.

| Event | Sent when |
|---|---|
| `firing` | a `(code, subject)` pair is new |
| `escalated` | its severity rose |
| `cleared` | it is gone |

- A standing alert is sent once. A lower severity is recorded but not sent.
- If sending fails, the state stays as it was and the next run tries again. A message can
  therefore arrive twice, with the same `delivery_id` if nothing changed in between.
- If control does not answer, the job sends `operator_health_unreadable` and clears nothing. A
  control restart during a run can cause one such pair of messages.
- A damaged state file starts empty, so standing alerts are sent again.

Exit codes: 0 done or disabled, 1 health unreadable or delivery failed, 2 configuration refused.
To test offline, use `--health-json FILE` (or `-` for standard input) with a separate state file.

If this job itself stops, no message is sent. Watch its unit with your host monitoring.

## Optional bounded restart

**Off by default.** After 3 failed probes in a row this restarts the service, at most 3 times in
24 hours. Then it stops restarting until you clear it.

**It never restarts the Salad guardian or executor, including pairs.** A money-safety restart is a
human decision. The restart program itself refuses those names, whatever is configured. It also
refuses `reasoning`, which is a manually started model run.

It needs systemd 249 or newer. For one service at a time:

1. Copy `tessera-probe-restart` to `/opt/tessera/deploy/systemd/`, owned by root and writable only
   by root, because it runs as root. The directories above it must be too.
2. Install `tessera-probe-failed@.service` and `tessera-probe-passed@.service`.
3. Copy `self-heal.conf.example` to
   `/etc/systemd/system/tessera-health-check@control.service.d/self-heal.conf`, then run
   `systemctl daemon-reload`.

It only restarts a service that is running, so one you stopped stays stopped. It therefore helps
only where the probe can find a hang: `control`, `approver` and `development-poll`. For
`development-poll`, a restart interrupts the step in progress; first set its probe age above your
longest step.

To change the limits, set `TESSERA_PROBE_FAILURES`, `TESSERA_PROBE_MAX_RESTARTS` or
`TESSERA_PROBE_WINDOW_SECONDS` in `/etc/tessera/probe-restart.env`.

After the limit is reached, find the cause, then:

```sh
sudo /opt/tessera/deploy/systemd/tessera-probe-restart clear control
```

To turn it off, remove the drop-in and run `systemctl daemon-reload`.

## Control readiness identity (v0.158.0)

`GET /health/ready` includes `instance_id`, `schema_version` (strict integer), and a hashed
`state_dir_digest` so operators and remote agent hosts can confirm which control instance and state
directory answered, while `GET /health` bytes stay unchanged. For systemd memory/network drop-ins
and host memory sizing (`dev/agent_host_probe.py`), see
`deploy/remote-agent-platform/README.md`.
