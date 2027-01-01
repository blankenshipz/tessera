# Credential health and rotation

Contract: [ADR 0103](decisions/0103-credential-expiry-health.md). Tessera reports the expiry of the
credentials its providers depend on (metadata only, never a value), refuses work that needs an
expired one, and has a supported way to rotate one.

## States

| State | Meaning | Blocks a stage |
| --- | --- | --- |
| `ok` | valid, more than 24 hours left | no |
| `warning` | valid, under 24 hours left | no (an event records it) |
| `expired` | past its expiry | yes |
| `revoked` | revoked in the store | yes |
| `version_mismatch` | the profile pins a `credential_version` the store does not hold | yes |
| `unknown` | the control service cannot read the credential store | no (reported only) |

## Where to look

- `GET /credential-health` (a human, or an agent with `provider_trust:read`): every credential, its
  state, version, expiry and seconds remaining.
- `GET /credential-health` also lists `worker_enrollments`: each registered worker credential
  (an executor enrollment, a development poller) with its renewable expiry, its seven-day bound
  (`not_after`) and a severity: `warning` at 24 h or less to the bound, `critical` at 6 h or less
  (or when renewals stopped and the expiry is 6 h away), `expired` once control refuses it
  ([ADR 0240](decisions/0240-worker-enrollment-rotation.md)). Ids and times only.
- `GET /operator/health`: the same summaries among the other health checks, with the alerts
  `worker_enrollment_expiring`, `worker_enrollment_expiring_critical` and
  `worker_enrollment_expired`.
- `GET /operator/audit`: one `worker_enrollment.expiring` event per enrollment and crossing,
  recorded by a scan inside `tessera serve` every five minutes.
- MCP: the read-only tool `tessera_credential_health`.

The control service needs read access to the private credential directory, set with
`serve --salad-credential-directory DIR` (the directory must be owned by the service user, mode 0700).
Without it every state is `unknown`.

## Schedule renewals with a margin

Control issues and renews agent and worker credentials at most 24 hours ahead, and never revives an
expired one. A renewal once a day therefore runs minutes before the expiry, and one failed attempt
lets the credential lapse. Every 12 hours is not enough either: the second run after a renewal comes
about when the credential expires. **Renew every 8 hours for a 24-hour credential, and at most every
third of the lifetime for a shorter one** (every 4 hours for 12 hours). After a renewal there is then
one scheduled run and one retry before the expiry; the third run comes at or after it. A random delay
of the timer counts against the margin.

| Credential | Example units | Every |
| --- | --- | --- |
| Live agent host | `deploy/systemd/tessera-renew-agents.timer` | 8 h |
| Connector (an MCP client or gateway with its own agent credential) | `deploy/systemd/tessera-renew-connector.timer` | 8 h |
| Stable executor | `deploy/executor/tessera-executor-renew.timer` | 8 h |
| CPU poller enrolled as a stable executor | `deploy/executor/tessera-cpu-worker-renew.timer` | 8 h |

**The first renewal matters too.** `scripts/enroll_local_mcp.py` issues a credential for 60 minutes
unless you pass `--duration-minutes` (at most 1440), and a calendar timer may first run hours later.
Bind the name, then enable the timer: the connector and agent host timers renew within minutes of
their start (the agent host's not before five minutes after boot). If the timer already runs when you
replace a credential, renew at once with `systemctl start tessera-renew-connector.service` (or
`tessera-renew-agents.service`). An expired credential must be enrolled again.

**Check that the first renewal succeeded**, for a connector with
`systemctl start tessera-renew-connector.service`: the command fails if the renewal fails, and
`journalctl -u tessera-renew-connector.service` shows the new expiry or the refusal (add `--user` to
both for a user unit). Enrolling with `--duration-minutes 1440` leaves more time to notice a failure,
but does not show that renewal works.

If you have a timer of your own, compare its next run with the expiry the last renewal printed:
`systemctl list-timers` (with `--user` for a user timer) shows the next run. Change the schedule when
less than half of the lifetime is left at that time.

The simplest way to update a timer installed from these examples is to copy the new `.timer` file over
yours, then run `systemctl daemon-reload` and `systemctl restart NAME.timer`. A drop-in you added
earlier still applies on top of the copied file, so check `systemctl cat NAME.timer`.

To use a drop-in instead (`systemctl edit NAME.timer`), note that an empty assignment to any trigger
setting, such as `OnCalendar=`, clears **all** triggers of the timer, not only the calendar ones:
`OnActiveSec=`, `OnBootSec=`, `OnUnitActiveSec=` and the others go too. After the empty line, list
every trigger the timer should keep. For the connector timer:

```ini
[Timer]
OnCalendar=
OnActiveSec=1min
OnCalendar=*-*-* 00/8:15:00 UTC
Persistent=true
```

The agent host timer has no calendar schedule, so keep its two triggers:

```ini
[Timer]
OnUnitActiveSec=
OnBootSec=5min
OnUnitActiveSec=8h
```

The executor timers have only a calendar schedule. For the stable executor (the CPU worker example
uses `02/8:45:00`):

```ini
[Timer]
OnCalendar=
OnCalendar=*-*-* 01/8:30:00 UTC
Persistent=true
```

After a drop-in, also run `systemctl restart NAME.timer`.

A renewal never passes seven days after the credential was issued. `tessera agent renew-host` asks for
24 hours by default, so it is refused from six days after issue and the credential can end during the
seventh day. Enroll a new one within six days.

## What a refusal looks like

At submit or approval a stage on a provider with a blocking state is refused (409) with the reference,
version, expiry and the rotation hint. The refusal is only the 409 answer: no durable record is written for it. Only waits, skips (on the
placement receipt) and stuck findings are recorded. During placement the candidate is skipped as
`credential_unavailable`, with that reason on the placement receipt. A running single-provider stage
fails before any hold; the campaign stop reason is `credential_expired` or `credential_revoked`,
and the event `campaign.stage_credential_blocked` records it. A `credential_version_mismatch` (the
profile pins another version than the enrolled one, as mid rotation) holds the stage instead (ADR
0304): `campaign.stage_waiting_credential_version_mismatch` records it once per pinned/enrolled pair,
nothing is reserved, and the stage goes on once the profile's `credential_version` matches and
`tessera serve` restarts.

## Rotating, step by step

For the one-command `tessera credentials reenroll` flow and the MCP tool that shows the owner the
exact command, see [re-enrolling an expired credential](operations/credential-reenrollment.md).
The enrollment-tool steps below remain valid.

Run as the user that owns the private credential directory, in a terminal you control:

1. `python -m tessera_operator.salad_enroll rotate --credential-directory DIR --reference credential-ref:NAME
   --expires-in-hours N`. The new key comes from a hidden prompt; to pipe it instead add `--secret-stdin`
   and supply it on stdin (never as an argument or environment variable). It enrolls the next version.
2. Set the profile's `credential_version` to the version printed, for example
   `tessera providers update --file ... --section salad-profile --key NAME --entry-json '{"credential_version": N}'`.
3. Restart the control, guardian and executor services so they resolve the new version.

To extend the same key without changing it (at most 24 hours per call): `renew --credential-directory DIR
--reference credential-ref:NAME --expires-in-hours N`, then step 2 and 3 with the printed version.

Neither command is reachable through the API or MCP, prints a secret, or accepts one as an argument.
