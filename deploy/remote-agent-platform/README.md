# Ordinary installed remote-agent services

These Linux **systemd >=247** examples separate control, supervised reasoning and
an A2A reference peer. They run installed entrypoints/modules, not a development
receipt or desktop process. They are templates for an **operator-selected host**;
adding these files does not select a host, install units, enable services, enroll
agents or authorize inference. To bring an existing host to this layout, follow the
[host cleanup and rollout checklist](#host-cleanup-and-rollout-checklist).

## Install the reviewed application artifact

On the explicitly selected host, install a reviewed wheel into an immutable
operator-owned virtual environment. Use Python >=3.11. A2A is optional and requires
the pinned official SDK extra `a2a-sdk[http-server]==1.2.1`; MCP is a separate extra.
Do not install an unpinned SDK to get past a compatibility failure.

```sh
sudo python3 -m venv /opt/tessera/venv
sudo /opt/tessera/venv/bin/python -m pip install '/ABS/REVIEWED/tessera_control-0.1.0-py3-none-any.whl[a2a,mcp]'
/opt/tessera/venv/bin/tessera --help
/opt/tessera/venv/bin/tessera-reasoning --help
/opt/tessera/venv/bin/tessera-a2a-peer --help
/opt/tessera/venv/bin/python -m tessera_agent.service_startup --help
```

The absolute reviewed artifact path is supplied by the operator. Dependency
installation is not provider inference. This example does not download OpenCode,
alter the coding service or enroll its owner account.

Create three distinct service users, private persistent directories and the
configuration directory. The agents and the approver run as two more users, created in
[step 3 of the checklist](#3-create-the-delegation-and-the-approver-credential). These are operator actions on the selected host, not
commands to run on a development laptop by default:

```sh
sudo useradd --system --home-dir /var/lib/tessera-control --shell /usr/sbin/nologin tessera-control
sudo useradd --system --home-dir /var/lib/tessera-reasoning --shell /usr/sbin/nologin tessera-reasoning
sudo useradd --system --home-dir /var/lib/tessera-a2a --shell /usr/sbin/nologin tessera-a2a
sudo install -d -m 0700 -o tessera-control -g tessera-control /var/lib/tessera-control
sudo install -d -m 0700 -o tessera-reasoning -g tessera-reasoning /var/lib/tessera-reasoning
sudo install -d -m 0700 -o tessera-a2a -g tessera-a2a /var/lib/tessera-a2a
sudo install -d -m 0700 /etc/tessera /etc/tessera/credentials
sudo -u tessera-control /opt/tessera/venv/bin/tessera init --state-dir /var/lib/tessera-control
```

Initialization outputs file **paths**, not token values. Leave owner auth material
private in control state; do not insert it in agents, peer profiles, unit files,
shell command lines or the journal. Use the existing human-authenticated enrollment
API to issue separate project/destination-scoped test/workload agent credentials
and bounded authority. Enrollment and grants are not inferred from installation.
For an existing database, take an authorized backup and run the supported `tessera
migrate` workflow before starting the new service; never initialize over a restore.

## Units and references

Install the drop-ins first, then the reviewed `.service` templates (the units need the shared
port), from this directory:

```sh
sudo install -D -m 0644 -t /etc/systemd/system/tessera-.service.d tessera-.service.d/*.conf
for unit in agents approver reasoning a2a-peer; do
  sudo install -D -m 0644 -t "/etc/systemd/system/tessera-$unit.service.d" "tessera-$unit.service.d"/*.conf
done
sudo install -m 0644 -t /etc/systemd/system tessera-*.service
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/tessera-control.service \
  /etc/systemd/system/tessera-agents.service \
  /etc/systemd/system/tessera-approver.service \
  /etc/systemd/system/tessera-reasoning.service \
  /etc/systemd/system/tessera-a2a-peer.service
```

This directory's defaults bind **only 127.0.0.1** (control 8765, peer 8771).
There is no public listener, reverse proxy, wildcard CORS, ambient cluster target
or provider host. Remote access requires an independently approved TLS/tunnel
profile with explicit origin/tenant/authentication. Do not simply switch bind to
`0.0.0.0`. The supervisor's configured control/harness destinations require HTTPS
off host and use no proxy/redirect fallback. Each approved A2A instance needs its
own user/state/config/unit and explicit collision-free `listen_port` in its profile;
this supplied unit describes one peer, not two independent peers already running.

| Unit | Private persistent state | Named manager credential sources |
| --- | --- | --- |
| control | `/var/lib/tessera-control` | No agent token; own bootstrap owner credential stays in control state |
| reasoning | `/var/lib/tessera-reasoning` | `profile`, `prompt`, `agent-token`, `harness-password` |
| A2A | `/var/lib/tessera-a2a/peer.sqlite3` | `profile`, `agent-token` |

### The control port

`tessera-.service.d/10-control-port.conf` sets `TESSERA_CONTROL_PORT` (8765) once. systemd applies a
drop-in in `tessera-.service.d/` to every `tessera-*.service`, and control's `--port` and the
`--control-url` of the agents and the approver all expand that variable. To use another port, edit
that one value, run `systemctl daemon-reload` and restart the three services. Without the drop-in the
variable is empty and they fail to start. The JSON profiles of reasoning and the A2A peer, and any
client that names a control URL (such as `deploy/systemd/tessera-renew-agents.service`), hold their
own value: change it there too.

### Memory limits

| Unit | `MemoryHigh` | `MemoryMax` | `MemorySwapMax` |
| --- | --- | --- | --- |
| agents | 512M | 768M | 128M |
| approver | 192M | 256M | 64M |
| reasoning | 384M | 512M | 128M |
| A2A peer | 256M | 384M | 64M |

Each unit's `20-memory.conf` sets these. Above `MemoryHigh` the kernel reclaims memory and slows the
unit; at `MemoryMax` it kills, and `Restart=on-failure` starts the unit again. `MemorySwapMax` keeps
the excess from moving to swap without limit. They are starting values, not a measurement of your
host. Size them with `dev/agent_host_probe.py` (step 5 of the checklist) and put your own values in
a later drop-in, for example `/etc/systemd/system/tessera-agents.service.d/60-local.conf`:

```ini
[Service]
MemoryHigh=768M
MemoryMax=1G
```

Control has no shipped limit: its need grows with the database and the campaigns it runs. The probe
reports it too.

### Network limits

Each unit's `30-network.conf` sets `IPAddressDeny=any` and then allows only what the unit needs. The
filter covers incoming and outgoing traffic, and an allowed address wins over the denial.

| Unit | Allowed |
| --- | --- |
| approver, A2A peer | loopback |
| agents, reasoning | loopback and the published address ranges of the Claude API |

- **Model provider.** systemd filters by address, not by name. The ranges come from
  [Anthropic's IP address page](https://platform.claude.com/docs/en/api/ip-addresses); check it if
  model calls start to time out. The exact-host allowlist in Tessera still applies.
- **DNS.** `systemd-resolved` on `127.0.0.53` works as is. If `/etc/resolv.conf` names another
  resolver, add its address for agents and reasoning.
- **Anything off this host** (a remote control plane, an OpenAI harness that is not on loopback, an
  A2A listener behind a proxy on another host) needs its address in `60-local.conf`, for example
  `IPAddressAllow=192.0.2.10`. These lines add to the shipped ones.
- **Control has no address filter.** Its campaign runner and configured integrations call provider
  APIs that publish no fixed ranges. Use a host firewall there.
- The filter needs cgroup v2 and BPF support. Where the kernel lacks it, systemd logs a warning and
  runs the unit unfiltered, so check the journal after the first start.

### Start limits

The approver exits 75 while the control plane is unreachable at its start. It tries again every 30
seconds and gives up after 20 starts in 15 minutes (about 10 minutes of quick failures). After that,
run `sudo systemctl reset-failed tessera-approver.service` and start it.
The agent host does not wait: if control does not answer at its start, it exits 78 and stays
stopped. Start it after control is ready, and check it after a reboot.

### Credential files

All source profiles, prompts and credential files under `/etc/tessera` must be
root-owned mode 0600, and its directories mode 0700. Deliver content through the
approved secret provisioner or private-file handoff, never shell literals,
`Environment=TOKEN=...`, unit environment files or printed exports. `LoadCredential`
copies those explicitly named files into the manager's private runtime credential
directory accessible to the service user. The fixed startup mapper validates
private owned regular files and rejects final symlinks, invalid token bytes and
unexpected environment mappings. It never reads OAuth/keychain/auth databases.

Because existing runtime clients consume environment references, the mapper places
only the designated workload tokens in the child environment (not argv/logs). The
service user/root can still inspect that process environment; this is not encrypted
memory or a defense against host root. Distinct service users and OS isolation are
required. Provider API keys, `PYTHONPATH`, loader overrides and arbitrary parent
environment are not forwarded. The mapper cannot run an arbitrary command.

### Installing a model API key as a credential reference

For a destination that needs an API key, do not write the key by hand. The base unit already loads
`model-credential` and `anthropic-api-key` (see below); run `tessera-service-credential install --service
tessera-reasoning --name anthropic-api-key --owner OWNER --reference REFERENCE` as root with the secret on
standard input. It refuses a general `ANTHROPIC_API_KEY` in the environment or the unit, writes **both** the key
file and the `reasoning-model-credential` reference file (root-owned, 0600, atomically), refuses if the
profile's `credential_ref` is not `anthropic-api-key://OWNER/REFERENCE`, and records a receipt with the
reference and fingerprint only. The service's start-up mapper then admits it as it admits any such files. A
unit of your own needs the two `LoadCredential=` lines. To roll back, stop the unit and run
`tessera-service-credential withdraw --service tessera-reasoning --name anthropic-api-key --owner-label WHO`
as root (both files removed together, receipted; never delete them by hand). See
[service credentials](../../docs/service-credentials.md).

### First-call readiness

Before the first model call, run `tessera-reasoning-readiness check` (see
[first-call readiness](../../docs/first-call-readiness.md)). It is read-only, never reads the API key
and never calls the model; it reports `ready_except_key` until the key credential is placed.

### Reasoning profile and separate harness admission

Prepare `/etc/tessera/reasoning.json` from
[the runtime runbook](../../docs/remote-reasoning-runtime.md), with exact enrolled
credential/grant/revision/epoch, model/destination, prompt digest, usage bounds and
approved dedicated harness release/schema/permissions (harness fields apply to the OpenAI path only). For this startup profile,
the environment names are fixed:

- `agent_token_env`: `TESSERA_REASONING_AGENT_TOKEN`, mapped from
  `/etc/tessera/credentials/reasoning-agent-token`.
- `harness_token_env`: `TESSERA_REASONING_HARNESS_TOKEN`, mapped from
  `/etc/tessera/credentials/reasoning-harness-password`.
- `harness_auth_mode`: `basic` for the native V2 endpoint. Its password
  authenticates HTTP only; it is neither an owner Tessera token nor provider key.
- Prompt bytes: `/etc/tessera/reasoning-prompt.txt` (at most 8192 bytes), delivered
  through the `prompt` reference. The digest must match exact bytes.

- Anthropic (default): Tessera's own client calls the Messages API directly; there is no
  harness, no Claude subscription and no Claude Code runtime on this path (a Claude Code
  runtime could later be a separate optional provider). The base unit loads two credentials
  besides profile, prompt and agent-token:
  `model-credential` from `/etc/tessera/credentials/reasoning-model-credential` and
  `anthropic-api-key` from `/etc/tessera/credentials/reasoning-anthropic-api-key`. The profile
  uses `"account_mode": "anthropic-api-key-ref"`, `"model": {"providerID": "anthropic", ...}`
  and `"credential_ref": "anthropic-api-key://OWNER/REFERENCE"` (operator labels, not secrets),
  plus `limits` and operator-pinned `pricing_cents_per_mtok` (see the runbook). The
  `model-credential` file content must equal `credential_ref` exactly (one line, trailing
  newline allowed). Both files must be private non-empty regular files; Tessera never reads
  them into logs, errors, argv or the child environment.
- Create both files with the installer above (preferred): it keeps the key off the command line, the
  environment and the shell. If you must create the key file by hand, make it root-owned, mode 0600, without
  exporting it or placing it in a shell variable, repository or env file, and use a root editor such as
  `sudoedit`, or disable echo first: `stty -echo; sudo install -m 0600 -o root -g root /dev/stdin
  /etc/tessera/credentials/reasoning-anthropic-api-key; stty echo` (paste, Enter, Ctrl-D). The harness password (`harness_token_env` above) is loaded only by the
  OpenAI drop-in, not by the base unit.
- OpenAI included ChatGPT OAuth (optional alternative, OpenCode V2 harness): install
  `tessera-reasoning.service.d/openai.conf.example` as
  `/etc/systemd/system/tessera-reasoning.service.d/openai.conf` (`install -m 0644`), then
  `systemctl daemon-reload`. It resets the list with an empty `LoadCredential=` and re-adds
  only profile, prompt, agent-token and harness-password, so no Anthropic credential is loaded.
  Verify with `systemctl show -p LoadCredential tessera-reasoning`. Remove it and
  `daemon-reload` to return to the Anthropic default. There is still one unit, manual start,
  not enabled at boot.
- Optional profile `input_class` (`public` | `private_code_approved` | `private_derived`;
  missing reads as `private_derived`) is recorded on per-call model receipts.
- Optional profile `control_ca_file` (absolute path to a PEM CA bundle for the control URL,
  e.g. under `/etc/tessera/`; validated as an absolute path) is passed to the MCP server child
  only as `TESSERA_CONTROL_CA_FILE`.
- **Upgrading:** existing OpenAI deployments must install the `openai.conf` drop-in (above)
  before updating the unit file, because the base unit now loads `model-credential` and
  `anthropic-api-key` and systemd refuses to start if those sources are missing. Existing
  deployments moving to Anthropic must create both credential files and switch the profile;
  then `systemctl daemon-reload`.
- **Deploy order:** upgrade the control plane before the reasoning supervisor. The control-side
  provenance model rejects unknown fields (the new `rate_limit` records and `tool_turn` field), so an older
  control plane would reject them until the run's outbox bound halts it.
- **Egress:** `api.anthropic.com:443` is on the model-runtime allowlist and Tessera's transport
  enforces it (https only, exact host and port checked before connecting, environment proxies
  ignored, redirects refused). Host firewalling remains recommended defence in depth. No sandbox
  or campaign egress is added. For an OpenAI profile the pinned harness connects and no
  network-level enforcement for it is implemented; host firewalling is the operator's
  responsibility.
- Per-call and daily token/cost caps are enforced before each billed call and every call is
  receipted ([ADR 0083](../../docs/decisions/0083-model-call-receipts.md)).
- **Tool use (Anthropic runtime):** deny by default. With deny-all `permissions` no tools are
  offered. The profile may allow exact `tessera_*` tools, which run through the existing
  `tessera_mcp` server with the same agent token file (`agent-token` in the credentials
  directory; never argv or logs); then `tool_catalog_sha256`, `limits.max_tool_calls` and
  `limits.max_tool_result_bytes` are required and `max_steps` bounds turns. Each turn and each
  tool call is receipted by digest only (no inputs or results), one row per call with a
  `status`: an intent row (`started`) is written before the call and completed once to
  `succeeded`, `error` or `uncertain`; denied calls are `denied`; calls not run are `refused`
  with a `skip_reason` (a fence code, or `turn_limit_reached` for tools requested on the last
  allowed turn). A call with an unknown outcome (timeout, transport loss, crash; `started` rows
  at the next tick become `uncertain`) is never retried and halts the run `tool_call_uncertain`.
  Caps and budget count across turns, and the kill switch is checked before each turn and before
  each tool call; if it trips, that call and the rest of the turn's calls are recorded `refused`
  with the fence code, none runs, and the run halts with that code. Each tool-using turn adds
  one aggregated provenance record once its rows are terminal (bounded; one overflow record, then
  journal-only). A definite rejection after turn 1 backs off and resumes without replaying turns
  or tool calls, including after a restart: the paused conversation is kept in a private
  `<state_dir>/pending/<run_id>.json` (0600; only its digest is journalled), verified against the
  journal and run totals before resuming, and deleted when the run ends; invalid state halts
  `model_resume_state_invalid`. No egress is added: tool calls go to
  the control plane. The OpenAI/OpenCode path runs tools in its harness and has no per-tool
  digest receipts (gap). See [the runbook](../../docs/remote-reasoning-runtime.md).
- Startup exits 78 (no restart) if `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or
  `CLAUDE_API_KEY` is present in the unit environment, before the profile is read.
  The key is supplied only through the credential file; do not add `Environment=`/`EnvironmentFile=` for them.

For the OpenAI path the service never starts OpenCode. Its harness is a **separately approved
externally supervised operator service**, with an owner-bound login (OpenAI included ChatGPT
OAuth) and pinned financial guardrails. See the exact guarded setup in the runtime runbook. The
guarded wrapper is macOS-specific and fixes owner config/data
paths; do not transplant those owner paths/account files to a Linux worker. An
approved compatible guarded harness service and secure HTTP reference are still
required for that path; raw OpenCode or a shared coding endpoint is not a fallback.

Reasoning has **no `[Install]` target** and requires
`/etc/tessera/reasoning.admitted`. Only after profile/harness/grant admission should
a person admit it with their own session credential, or the operator with the host owner token on a
host with no enrolled person. Agents, workers and delegated identities are refused. The command
records who admitted it, with which kind of credential, the caps and
the expiry on receipts and writes the marker with a reference to that record
([ADR 0163](../../docs/decisions/0163-reasoning-admission-delegation-record.md)); then
explicitly start one bounded run:

```sh
# a person's session; on a host with no enrolled person use --owner-header OWNER_HEADER_FILE instead
sudo tessera reasoning admit --session-header SESSION_HEADER_FILE --expires-in 86400
sudo systemctl start tessera-reasoning.service
sudo systemctl status tessera-reasoning.service
```

A hand-made empty marker still satisfies the unit, but readiness reports it as
`unrecorded`. The admission is **not** human grant issue or billing proof. It cannot bypass runtime/MCP grant, epoch, expiry or quota checks.
Do not `enable` this unit or add it to a boot target. A completed/failed/fenced run
retains its journal. An OS/process failure can resume acknowledged sessions under
`Restart=on-failure`; pending/uncertain calls cannot be replayed. The supervisor is
one-shot: exit 0 is a completed run (or a run identity already completed before this
start, logged as already closed with no model call), 1 a crash (the only exit that is
restarted), 2 a fenced or stopped run, 77 a refusal (supervisor already running,
run identity bound to another profile) and 78 invalid startup references; 2, 77 and 78
suppress automatic restart. No automatic new run identity/profile or replacement
inference is created: `tessera reasoning install --apply --new-run` writes a fresh
run identity for the next manual start.

### A2A profile

Copy `a2a-peer.example.json` into the private `/etc/tessera/a2a-peer.json`, replacing
all identifiers and the peer bearer digest with enrolled identities. `identities`
maps the SHA-256 of a **separately issued peer bearer** to exact tenant/project/
sender identity; it does not contain the bearer itself. The supplied placeholder
must not be used as an authenticated live profile. `control_token_env` must be
`TESSERA_A2A_CONTROL_TOKEN`, mapped from the recipient workload credential source
`/etc/tessera/credentials/a2a-control-agent-token`. Database must be exactly
`/var/lib/tessera-a2a/peer.sqlite3` for this unit. Use a separate profile/state per peer.
`listen_port` defaults to 8771 and may be an operator-selected integer 1024..65535
for another instance; the mapper still fixes the bind address to `127.0.0.1`.
Keep the advertised `public_url` consistent with the admitted listener/TLS route.

After enrollment and peer identity/delegation review, create the admission marker
and explicitly start the installed pinned-SDK peer:

```sh
sudo install -m 0600 /dev/null /etc/tessera/a2a-peer.admitted
sudo systemctl start tessera-a2a-peer.service
sudo systemctl status tessera-a2a-peer.service
```

This A2A 1.0 JSON-RPC service is a governed **reference exchange**, not an agent
reasoner or arbitrary experiment runner. Delegated effective authority is checked
through its own control credential. Restart preserves the reference/task ledger.
An A2A task cancel changes the peer ledger; it is not proof of experiment/provider
termination. No hidden inference, SDK mock or invented protocol receipt is involved
in the service examples.

## Start, enable, stop and drain

Only control may be enabled for boot after initialized-state/readiness review:

```sh
sudo systemctl enable --now tessera-control.service
sudo systemctl status tessera-control.service
```

`active` means a live OS process, not authenticated API readiness or completed
research. Check the existing control `/health/ready` contract, authenticated scoped
API access and schema readiness before admitting work. Process status and an A2A
agent card are not model-reasoning or experiment-completion evidence.

`/health/ready` also says which control plane answered, without a credential:

| Field | Meaning |
| --- | --- |
| `instance_id` | Opaque id of the control database. It survives restarts and changes on a restore; a copied state directory keeps it. |
| `schema_version` | The schema stored in that database, also when it is not the one this release needs. |
| `state_dir_digest` | SHA-256 of the resolved state directory path. The path itself is never shown. |

`instance_id` and `schema_version` are `null` when the database cannot be read. To compare the
digest with a directory you expect: `printf %s "$(realpath /var/lib/tessera-control)" | sha256sum`.

**Drain reasoning:** first use the human control API to revoke/expire the exact
agent authority (and separately cancel named execution grants when needed). Then
`sudo systemctl stop tessera-reasoning.service`. Its fixed `ExecStop` records the
local durable stop request before systemd signals the supervisor. The supervisor
fences new calls and asks only the dedicated harness session to interrupt with
resume disabled. Read the private runtime terminal receipt/journal:
`stop_acknowledged` is not provider termination; `stop_unknown` needs reconciliation.
If SIGKILL, timeout or host loss occurs before acknowledgement, no exit code proves
termination. The next admitted restart must use the same private journal; uncertain
effects remain uncertain. Do not replace the run to conceal them.

**Drain A2A:** stop new submissions by `sudo systemctl stop tessera-a2a-peer.service`;
retained tasks/messages/references survive. Resolve/cancel outstanding peer tasks
through the typed peer interface before stopping when required. Cancel real
execution separately through Tessera. Do not delete the ledger to make it look drained.

**Drain control:** revoke/cancel/drain named authority and remote workers using the
existing worker workflow, verify independent provider termination/accounting as
required, then `sudo systemctl stop tessera-control.service`. Closing Electron or
stopping control does not terminate remote work automatically. Reuse
[the remote dispatch worker deployment](../kubernetes/remote-dispatch-worker.example.yaml)
and its approved lease/channel/output workflow; these templates do not modify it.

Remove admission markers to block subsequent manual reasoning/peer starts only
after recording the stop state; removing a marker does not stop an already running
unit. `systemctl disable tessera-control` removes boot enablement, not a running
process; use `stop` separately. No automated destructive teardown is supplied.

## Talking to the agents

`tessera-agents.service` (ADR 0256) is the always-on supervisor for the named live agents. It is
separate from the one-shot `tessera-reasoning.service`, which is unchanged; do not run both with
one project's agent token at the same time.

**Files.** `/etc/tessera/agents/` holds, per agent, a profile `<agent>.json` and an owner-only
policy `<agent>.policy.json`, plus `platform-agent-manifest.json`
(`tessera mcp manifest --agent-view`). Start from the chem-researcher profile `deploy/remote-agent-platform/agents/chem-researcher.json`
and its policy `chem-researcher.policy.json` beside it: replace `PROJECT_ID`, the model
`credential_ref` and the operator-pinned pricing. The profile allows the read tools, proposing
and submitting campaigns within the caps, research/review jobs (submit, read the job and its
receipt digests, list and read findings; the host credential needs `review:submit` and
`review:read`) and campaign logs (`campaign:logs`), notes, memory records and context search
(`loop:pause`), `ask_owner`, `request_decision` and one level of subtasks; each run is at most 24 steps and 1800 s; a schedule tick wakes the agent every 6 h
(`schedule_hours`, or `schedule_minutes` from 1 to 10080; not both). The unit polls every 15 s
(`--poll-seconds 15`); remove any drop-in that lowers it.
The files must be root-owned and not group/other-writable, or the agent does not run. Changing a
policy file is the owner's (operator's) act; an agent can only read its caps
(`read_agent_budget`).

**Default caps** (policy file; enforced at the agent host's tool boundary, under every platform
cap, never raising one): model spend 300 cents/day (inside the profile's 500 cents/day, 50 cents
per call; a review job's whole `budget_cents` is held against the same daily cap when it is
submitted, `agent_cap_model_day`, and released only if control refuses the submit); compute (the campaign's reserved budget cap) 100 cents per campaign, 300 cents per UTC
day, 1000 cents per ISO week; at most 1 live agent campaign; campaign width 1 stage. Live
campaigns and width also go through the ADR 0254 layers: the effective value is the lowest of the
policy and the project, operator and route layers, and an agent never raises past a limit a
person set. An agent may only lower (or keep) a campaign's limit; a person raises limits (ADR 0281,
`agent_cap_concurrency`). The width is written once the campaign runs (within a supervisor tick), so it is
not a hard cap at submission; the project, operator and route layers bind from the start. A
stopped or cancelled campaign keeps counting against the daily and weekly caps. Refusals are
logged with stable codes (`agent_cap_*`, `agent_proposal_submitted` for the same campaign
submitted twice in one run, `sealed_partition`, `self_approval`, `agent_policy_unavailable`). Agent campaigns wait for owner approval unless the
policy names an owner-created delegation and the campaign is within its auto-approve cap.

**Model key.** As for reasoning: the key reaches the process only through `LoadCredential` and
is read from `$CREDENTIALS_DIRECTORY` at call time. Start-up refuses `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN` and `CLAUDE_API_KEY` in the environment.

**Enroll the host's credential** with the standard scopes, from the source repository, as the user who
owns the owner header file:

```sh
/opt/tessera/venv/bin/python scripts/enroll_local_mcp.py --hosted-agent \
  --control-url http://127.0.0.1:8765 --owner-header /abs/path/owner.header \
  --private-dir /abs/path/host-enrollment --project-id ID \
  --destination agents.local --duration-minutes 1440
```

It prints the new `principal_id` and `credential_id` and writes the token to `agent-token` in the
private directory. [The scopes](../../docs/agent-tools/tool-access-and-refusals.md#the-hosts-credential)
include every read a hosted agent's tools need, and no write that the agent does not already use for
campaigns, proposals and its own reports. The shipped template also requests review jobs: add
`--allow-review-jobs` for `review:submit`. Install the token as root:

```sh
sudo install -o root -g root -m 0600 /abs/path/host-enrollment/agent-token \
  /etc/tessera/credentials/agents-agent-token
```

**Bind each agent's name to the host** before the first start, so no other agent credential of
the project can report for it or read its inbox: `tessera agent host chem-researcher
--principal-id HOST_PRINCIPAL_ID --reason "agents host"` (the principal of the token in
`LoadCredential`). Without a binding the first principal to report a name holds it. After a
token rotation that gives the host a new principal, bind the new id (this reassigns the name);
`--release` frees it.

**Keep the host's credential alive** ([ADR 0337](../../docs/decisions/0337-host-bound-agent-credential-renewal.md)).
An agent credential is issued for at most 24 hours. The owner renews the bound host's credential
in place, so it keeps its principal (and so its own campaigns) and its token:
`tessera agent renew-host chem-researcher --owner-header FILE --project-id ID` (at most 24 hours
ahead per call). Control refuses an unbound or released name, a revoked or already-expired
credential, and any expiry past seven days after issue; then
[replace the credential](#replacing-the-hosts-credential).
`deploy/systemd/tessera-renew-agents.timer` runs it every 8 hours with the owner header passed
through `LoadCredential=`; it prints ids and the new expiry only.

<a id="replacing-the-hosts-credential"></a>
**Replacing the host's credential.** Do this when the credential can no longer be renewed, and after
an upgrade when its agents need a scope it lacks. A credential's scopes are fixed when it is issued:
neither an upgrade nor a renewal adds one. At start the host prints
`warning: credential_scopes_missing` with the scopes that a profile's tools need. A credential
enrolled before `--hosted-agent` existed lacks `data:read` and `experiments:read`, and usually
`review:read`.

The new credential is a new principal, and an agent acts only on campaigns that its own principal
submitted. So finish or cancel the agents' campaigns first: afterwards the host cannot read them.

1. For every agent of the host, run `tessera agent pause AGENT --reason "new credential"`. Wait until
   it has no open run and no live campaign.
2. Note the old credential's ID, from `result.json` of its enrollment or from `GET /credentials`
   as the owner.
3. Enroll a new credential with the command above, in a **new** private directory. Repeat any opt-in
   that the old one had, such as `--allow-review-jobs`.
4. Stop the service, install the new token over the old one, and bind **every** agent's name to the
   new principal:

   ```sh
   sudo systemctl stop tessera-agents.service
   sudo install -o root -g root -m 0600 /abs/path/host-enrollment/agent-token \
     /etc/tessera/credentials/agents-agent-token
   tessera agent host AGENT --principal-id NEW_PRINCIPAL_ID --reason "new credential" \
     --owner-header FILE --project-id ID
   sudo systemctl start tessera-agents.service
   ```

5. Check that `journalctl -u tessera-agents.service` shows no `credential_scopes_missing` for a scope
   you meant to grant, and that `tessera agent status AGENT` shows a recent report. Then run
   `tessera agent resume AGENT`.
6. Revoke the old credential, and delete the private directory's copy of the token:

   ```sh
   curl --fail-with-body -X POST -H @/abs/path/owner.header \
     -H 'Idempotency-Key: revoke-old-agent-host' \
     http://127.0.0.1:8765/credentials/OLD_CREDENTIAL_ID/revoke
   ```

**Enable only in a drain window** (no running campaigns, executor drained), after the files
above are reviewed: `sudo systemctl enable --now tessera-agents.service`. Installing the unit
file alone starts nothing.

**Talking.** Every command is an owner-only control API route (also listed as owner-tier MCP
tools `tessera_agent_*`); an agent credential is refused `owner_route_denied`. Each takes
`--owner-header FILE --project-id ID` (and `--control-url`):

```sh
tessera agent list                          # every agent: state, current run, spend today
tessera agent status chem-researcher        # + open proposals, waiting questions, last reply
tessera agent say chem-researcher "Propose one comparison for the open question in section 2."
tessera agent questions                     # what the agents are asking
tessera agent answer RUN_ID QUESTION_ID "Use the smaller dataset."
tessera agent log chem-researcher [--run RUN_ID] [--follow]
tessera agent proposals [--agent A] [--state submitted] [--export md|jsonl]
tessera agent proposal show PROPOSAL_ID
tessera agent approve PROPOSAL_ID --expected-spec-digest DIGEST
tessera agent pause|resume|stop chem-researcher [--reason TEXT]
tessera agent host chem-researcher (--principal-id ID | --release) [--reason TEXT]
```

A message is data for the agent, never a grant: it cannot approve, raise a cap or change the
toolset. `say`, an answer to a closed run, and a proposal's campaign being approved, blocked,
finished, failed, stopped or cancelled each wake the agent as a new run with a new run identity;
an answer to a `waiting_owner` run resumes that run, and so does the campaign a
`waiting_campaign` run waits for. A closed run is never rerun. The agent's reply is its run's final text, shown by
`log` and as `last reply` in `status`. `approve` is the ordinary owner approval of the
proposal's campaign, at the spec digest you reviewed (`tessera campaign get`).

**Stopping.** `pause` stops new runs and resumes until `resume`; `stop` ends the agent's open
runs (the ordinary per-run stop). The global kill is the project kill flag or the local marker
`/var/lib/tessera-agents/agent-loop.kill`; while engaged no run starts or resumes. Then
`sudo systemctl stop tessera-agents.service`; a later start resumes open runs from their logs.

**What an agent may do to its own campaigns** (ADR 0281). Through its loop (and, for pause and
resume, through its watchdog), an agent may pause, resume, cancel, cancel one stage, rerun
failed stages and lower the concurrency limit, but only on campaigns it submitted itself (`tessera_pause_campaign`,
`tessera_resume_campaign`, `tessera_cancel_campaign`, `tessera_cancel_campaign_stage`,
`tessera_rerun_campaign`, `tessera_limit_campaign_concurrency`). It may also read one campaign's
recorded facts (`tessera_campaign_watch_facts`) and ask to end a hung live check
(`tessera_end_hung_live_check`, below). The host and the control server both check:

- never another agent's or a person's campaign (`not_own_campaign`, usually seen as "not found");
- never a raise of concurrency, a cap, a budget, a delegation or a price (`agent_cap_concurrency`;
  the budget, approval and cap tools are not in the allowlist);
- a rerun only for an infrastructure failure (`agent_retry_not_infra`, `agent_retry_mode`,
  `agent_retry_budget`), or an exit-1 crash whose stop is confirmed, whose money is settled and
  whose container-log digest is empty or identical to an earlier exit-1 crash, at most 2 times
  per campaign (`retry_exit1_identical`; counted again when the new campaign is written, so two
  concurrent reruns cannot both pass); a scientific failure is never rerun;
- a plain-words reason of 1 to 300 characters on every call (`agent_ops_reason`);
- at most 6 operations per campaign per rolling hour (`agent_ops_rate`), and no resume within 5
  minutes of its own pause (`agent_ops_too_soon`); a second cancel is a no-op;
- cancel only through the ordinary cancel routes; an agent cancel never forces a settle;
- every call goes through the sealed check (`sealed_partition`).

**Watchdog.** While an agent has live campaigns, the supervisor runs its watchdog at most every 5
minutes, without a model call, through the same checks. It pauses only for: a lost lease on an
otherwise healthy stage; 3 or more distinct give-ups in 10 minutes; swap used of 10 GB or more;
available RAM below 0.5 GB. Database busy, HTTP 503 and similar errors are only counted and
reported, and a lone hung attempt never pauses. It resumes a pause it made itself (never one
the model made) after 5 calm minutes with at least 1 GB of available RAM, and only when its
facts read answered. It does not rerun crashes: an exit-1 rerun comes from the model loop when
it is woken by a failed campaign, under the server's exit-1 rule. A hang is reported once, with its predicted clear time (first lease issue
+ 2 hours); 30 minutes past that, with the lease fenced, the watchdog recommends ending the hung
live check but does not do it. Unknown inputs never pause. Today, the watchdog can only pause for
host RAM and swap: give-ups and lease expiries have no control-side record (read as unknown),
and a lost lease cannot yet be judged to be on a healthy stage. A paused or killed agent's
watchdog does nothing.

**Ending a hung live check** (ADR 0269). When a live check keeps polling after the route's stop
fenced its lease, the owner (or the agent, on its own campaign) may record that it ended:

```sh
tessera campaign end-hung-live-check --campaign-id ID --stage-key KEY --attempt N \
  --reason "Live check still polling 40 minutes past its predicted clear" --idempotency-key KEY
```

The server allows it only when the attempt is the stage's running attempt with no outcome, its
lease is fenced, and now is at least first lease issue + 7200 s + 1800 s; otherwise it refuses
(`hang_not_running`, `hang_not_fenced`, `hang_fence_unknown`, `hang_timestamp_unknown`,
`hang_too_early`, `hang_action_in_flight`) and writes nothing. A repeat answers
`already_requested`. The call records one event; the runner then moves the attempt to `unknown`.
It does not confirm a stop, free money or kill a process, and it does not by itself free the
campaign. Next step (also in the answer's `next_step`): once the executor records a confirmed
exit for the attempt, a person runs the ordinary reconcile, `POST
/execution-grants/{grant}/reconcile`. That settles the hold and stops the campaign with
`stage_failed:<stage>:observed_unknown`. A new hold needs a new decision by a person. Not yet
verified: whether the executor can still record its exit after the fence bumped the lease epoch;
if it cannot, this settle path is blocked.

**Reading what the agents did.** `tessera agent status <agent>` has an "Actions I took" section
in plain words (refusals too: "I tried to ... and was refused because ...") and a watchdog
line. `tessera agent log <agent>` lists every attempted operation, by the loop or the watchdog,
with its reason and outcome. Control events carry the reason too.

**Known limits.** Give-ups and lease expiries of the executor have no control-side record. The
watchdog only recommends ending a hung live check. Refused owner calls leave no record. The owner
digest is built from the agent host's records, not from server facts.

## The delegated approver

`tessera-approver.service` ([ADR 0353](../../docs/decisions/0353-delegated-approver-service.md))
asks the control plane to approve campaigns under an owner-signed delegation, so in-cap work does
not wait for a person. The control plane decides each request from the delegation's terms. It is a
separate party from the agents: its own user, state directory, run tree and credential.

1. **Sign a delegation** (a person): `POST /projects/{id}/approval-delegations`. Name its id in the
   agent's policy (`auto_approve.delegation_id` and `max_campaign_cents`).
2. **Enroll the approver's own agent credential** with `campaign:decide_delegated` and
   `loop:pause`, without any submit scope, for the destination `approver.local`. Put the token in
   `/etc/tessera/credentials/approver-token` (root, 0600). Never reuse `agents-agent-token`: the
   start refuses a credential that can submit, and the server refuses the submitting principal.
3. **Bind its name** so no other credential can report as it and its credential can be renewed:
   `tessera agent host delegated-approver --principal-id APPROVER_PRINCIPAL_ID --reason "approver"`.
   Renew it like the agent host's (`tessera agent renew-host delegated-approver`, see above).
4. **Write `/etc/tessera/approver/approver.json`** (root-owned, not group/other-writable):

   ```json
   {
     "version": 1,
     "project_id": "PROJECT_ID",
     "delegation_ids": ["DELEGATION_ID"],
     "approve_reruns": false,
     "approve_unrouted": false
   }
   ```

   `approve_reruns` also asks for re-runs. `approve_unrouted` also asks for campaigns that no agent
   host reported a route for (including one whose host has not reported yet). Both are off unless
   set, and those campaigns wait for the owner. A campaign routed to the owner or to another
   delegation is never asked for under this one.
5. **Create the `tessera-approver` system user, check, then enable.** The token is readable by root
   only and the state directory belongs to the service user, so run the checks through systemd:

   ```sh
   port=$(sed -n 's/^Environment=TESSERA_CONTROL_PORT=//p' \
     /etc/systemd/system/tessera-.service.d/10-control-port.conf)
   approver() {
     sudo systemd-run --pipe --wait --collect -p User=tessera-approver -p Group=tessera-approver \
       -p UMask=0077 -p StateDirectory=tessera-approver -p StateDirectoryMode=0700 \
       -p LoadCredential=approver-token:/etc/tessera/credentials/approver-token \
       /opt/tessera/venv/bin/python -m tessera_agent.delegated_approver "$@" \
       --config /etc/tessera/approver/approver.json --state-dir /var/lib/tessera-approver \
       --control-url "http://127.0.0.1:$port" --destination approver.local
   }
   approver check
   approver once --dry-run
   sudo systemctl enable --now tessera-approver.service
   ```

   `check` tests the configuration, credential and delegations and asks for nothing. `once
   --dry-run` lists what it would ask for and exits 0 when the listing worked. The code
   `flags_unread` is expected before the service's first report (there is no inbox to read the
   pause and kill flags from yet); later it means the service would ask for nothing. A dry run
   sends no request and no report, but it creates the state directory, lock and empty ledger and
   takes the lock, so stop the service first.

`GET /projects/{id}/unattended-authority` shows the delegations and what is left of them, approver
health, and what still needs a person. An approver that is `degraded` may still be approving: its
`serving` field says which delegations it asks under. On the host, `/var/lib/tessera-approver/decisions.jsonl`
records every request and answer, and `health.json` the last tick. An escalated campaign is asked
about once. To ask again, stop the service, run `sudo -u tessera-approver
/opt/tessera/venv/bin/python -m tessera_agent.delegated_approver recheck CAMPAIGN_ID --state-dir
/var/lib/tessera-approver`, and start it.

To stop it: `tessera agent pause delegated-approver`, the project kill flag, the marker
`/var/lib/tessera-approver/delegated-approver.kill`, or `systemctl stop`. Revoking the delegation
ends its authority on the server.

## Host cleanup and rollout checklist

Do this on the chosen host, in a drain window (no running campaigns, executor drained). Commands run
from this directory of a reviewed checkout. Do not go on while a step's check fails.

### 1. Retire or label any legacy control plane

- [ ] List what runs: `systemctl list-units --all 'tessera*'` and `sudo ss -ltnp`. Look for a second
  `tessera serve`, also outside systemd (a container, a user unit, a shell).
- [ ] Ask each one which control plane it is, and note the three identity fields:
  `curl -s http://127.0.0.1:PORT/health/ready`. An older release answers without them.
- [ ] Decide which one is authoritative. Drain the other, take a backup, then
  `sudo systemctl disable --now UNIT`. Keep its state directory until the backup has been verified.
- [ ] If an old one must keep running, label it: give it its own port and state directory, and set
  `Description=LEGACY Tessera control plane, do not use` with `sudo systemctl edit UNIT`.

### 2. Provision the model credential and the admission marker

- [ ] Install the key with `tessera-service-credential install` as in
  [Installing a model API key](#installing-a-model-api-key-as-a-credential-reference). It writes the key
  file and the reference file that both reasoning and the agents load.
- [ ] Record the admission: `sudo tessera reasoning admit --session-header
  SESSION_HEADER_FILE --expires-in 86400` as a person, or `--owner-header OWNER_HEADER_FILE`
  with the host owner token where nobody is enrolled. The header file must be root-owned, 0600. The agents and reasoning units do not start without
  `/etc/tessera/reasoning.admitted`, and a live model call is refused once it has expired.

### 3. Create the delegation and the approver credential

- [ ] Create the service users: `sudo useradd --system --home-dir /var/lib/tessera-agents --shell
  /usr/sbin/nologin tessera-agents`, and the same for `tessera-approver`.
- [ ] Sign the delegation, enroll the approver's own credential, bind its name and write
  `approver.json`: steps 1 to 4 of [The delegated approver](#the-delegated-approver).
- [ ] Check that `/etc/tessera/credentials` is mode 0700 and every file in it is root-owned, 0600.

### 4. Install the port, memory and network drop-ins

- [ ] If control already listens on another port, set that port in
  `tessera-.service.d/10-control-port.conf` first.
- [ ] Look for older overrides: `systemd-delta --type=extended`. Remove any that set a control URL,
  a port or a memory limit you no longer want.
- [ ] Run the install commands in [Units and references](#units-and-references), drop-ins before
  units. `systemd-analyze verify` must print nothing about these units.
- [ ] Add a resolver or remote address to `60-local.conf` if
  [Network limits](#network-limits) says you need one.

### 5. Check limits and sizing with the probe

- [ ] Run `sudo python3 ../../dev/agent_host_probe.py --format both`. It only reads: it restarts nothing and
  writes nothing. It needs only Python >=3.11, so the one file can be copied to the host.
- [ ] Read the notes. "MemoryMax is not set" means the drop-in is not in effect. A note that the
  suggested values exceed the host's RAM means the host is too small for these units together.
- [ ] Run it again after a day of real work and adjust `60-local.conf`. A suggestion without a
  measurement is only the shipped floor.

### 6. Verify a clean start

- [ ] Start control and wait until it is ready, then start the others:

  ```sh
  sudo systemctl enable --now tessera-control.service
  port=$(sed -n 's/^Environment=TESSERA_CONTROL_PORT=//p' \
    /etc/systemd/system/tessera-.service.d/10-control-port.conf)
  curl -s "http://127.0.0.1:$port/health/ready"
  sudo systemctl enable --now tessera-agents.service tessera-approver.service
  ```

- [ ] `/health/ready` answers 200 with `"status": "ready"`, the `schema_version` of this release, and
  the `state_dir_digest` of the directory you expect. Record `instance_id`: a different value later
  means another database, or a restored one.
- [ ] `tessera agent list` shows every agent `idle`, with a current report, and the approver is healthy
  in `GET /projects/{id}/unattended-authority`.
- [ ] The limits are in effect, and none of them reads `infinity`:

  ```sh
  systemctl show -p Id,ActiveState,NRestarts,MemoryHigh,MemoryMax,MemorySwapMax,IPAddressDeny,IPAddressAllow \
    tessera-agents.service tessera-approver.service tessera-reasoning.service tessera-a2a-peer.service
  ```

- [ ] `journalctl -b -u tessera-control -u tessera-agents -u tessera-approver` shows no refused start
  and no warning about IP address filtering.

**Roll back:** stop the agents and the approver, restore the previous unit files and drop-ins, run
`systemctl daemon-reload` and start control. Campaigns then wait for the owner again. No state is
changed by these files.

## What the checks do and do not show

The repository's tests check fixed command selection, credential mapping and denials, private
references, stop persistence, and the settings in these units and drop-ins. They do **not** show how
systemd enforces the sandbox, memory or address limits on your host, nor TLS, model calls, A2A peer
traffic, provider termination or unattended operation. Use the checklist above for those.
