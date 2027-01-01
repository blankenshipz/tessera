# Set up and verify an on-platform (hosted) agent in minutes

This guide takes you from an empty agents directory to a [hosted agent](hosted-agents.md) that
reports to the control plane. `tessera agent doctor` checks each step. It changes nothing, so you
can run it as often as you like.

For a trial on your own computer, without a model or systemd, follow
[your first agent with owner inbox guardrails](first-agent-with-owner-inbox.md) instead.

It covers the files and the checks. To issue the host's credential, install a model key and enable
the unit, follow [the agent platform guide](../deploy/remote-agent-platform/README.md#talking-to-the-agents).

## What you need

| Item | In the examples |
|---|---|
| Tessera, installed on the computer that runs the agents | `tessera` in your own shell; `/opt/tessera/venv/bin/tessera`, where the shipped units expect it, after `sudo` |
| A running control plane, and its loopback address | `http://127.0.0.1:8765` |
| An owner header file: a file owned by **the user who runs the command**, mode 0600, with one line `Authorization: Bearer ...` | `FILE` |
| The project's ID | `ID` |
| A directory for the agents' files, owned by root | `/etc/tessera/agents` |

Use the port that your control plane really binds. The shipped `tessera-control.service` listens on
8765, which is also the default of `tessera agent`, so the examples leave `--control-url` out. If
yours listens elsewhere, add `--control-url http://127.0.0.1:PORT` to every `tessera agent` command.

**Check the agents unit too.** The shipped `tessera-agents.service` has
`--control-url http://127.0.0.1:8000`, which is not the port of the shipped control unit. Make the
two agree before you start it. The doctor cannot see this: it does not read the units.

Do not use an agent's credential as the owner header: control refuses it.

### Which user runs what

| Step | Run as | Why |
|---|---|---|
| 1 (your copy), 4, 5, and 6 except enabling the unit (root) | yourself | these need only your own files and the control plane |
| 1 (`/etc/tessera/agents`), 2 and 3 | root | the platform guide makes `/etc/tessera` root-only (0700). As another user, the doctor reports `agents.files` as `[unreadable]` |
| 3, the state directory | `tessera-agents` | it belongs to the service's user |

The doctor accepts an owner header file only from the user who runs it: root cannot use yours, and
you cannot use root's. So check the files as root and the credential as yourself, in two runs. To do
both in one run as root, the header file must belong to root.

## 1. Write the profile and the policy

Each agent has two files with the same agent name: `<agent>.json` (goal, tools, limits, model) and
`<agent>.policy.json` (spend caps). [Hosted agents](hosted-agents.md#files) explains the fields.

Start from the templates `chem-researcher.json` and `chem-researcher.policy.json` in the source
repository, under `deploy/remote-agent-platform/agents/`. Replace `PROJECT_ID` in both, and in the profile the model's `credential_ref` and every `OPERATOR_PINNED` price. **No
check on this page notices a placeholder that you left in.**

To try the service without a model or its cost, use a
[scripted provider](decisions/0338-scripted-provider-for-hosted-agents.md) instead.

Check a copy that you own first:

```sh
tessera agent-run check --agents-dir ./agents --trusted-uid "$(id -u)"
```

Then put the files in `/etc/tessera/agents`, owned by root and not writable by group or others, and
check them again as the host will see them:

```sh
sudo /opt/tessera/venv/bin/tessera agent-run check --agents-dir /etc/tessera/agents
```

## 2. Generate the platform manifest

The manifest lists the tools of the installed release. As root, and again after every upgrade:

```sh
sudo /opt/tessera/venv/bin/tessera mcp manifest --agent-view \
  --out /etc/tessera/agents/platform-agent-manifest.json
```

## 3. Run the doctor offline

As root:

```sh
sudo /opt/tessera/venv/bin/tessera agent doctor --offline --agents-dir /etc/tessera/agents
```

This checks the installation and the files and opens no connection. For your own copy, run it as
yourself and add `--trusted-uid "$(id -u)"`. A correct setup prints:

```text
PASS  runtime.python  Python 3.12.16 is supported
PASS  runtime.packages  the hosted agent's modules can be imported
PASS  runtime.environment  no API-key variable is set in this environment
WARN  state.dir  not checked
      hint: pass --state-dir DIR (the host's own)
PASS  agents.files  1 agent profile and policy pair(s) load
PASS  agents.manifest  the host can load the platform manifest, which lists 187 tool(s); its digest was not compared with control
PASS  control.url  the control URL is a loopback address
WARN  control.live  skipped: --offline
      hint: run again without --offline
...
Result: no check failed (6 passed, 6 warnings, 0 failed)
```

The state directory belongs to the service's user, so check it as that user, after the unit has
created it:

```sh
sudo -u tessera-agents /opt/tessera/venv/bin/tessera agent doctor --offline \
  --state-dir /var/lib/tessera-agents
```

## 4. Add the control plane

As yourself:

```sh
tessera agent doctor
```

`control.live` and `control.ready` should now be `PASS`. No credential is sent.

## 5. Add the owner credential

As yourself, with a header file that you own:

```sh
tessera agent doctor --owner-header FILE --project-id ID
```

`owner.header` and `owner.access` should now be `PASS`. The credential is sent only after the
address has answered the liveness route. That does not prove which program answered, so make sure
that the port is your control plane's. Before the service first runs,
`hosted.agents` is a `WARN`: no agent has reported yet.

## 6. Start the service and see the agent live

[Bind the agent's name to its host and enable the unit](operations/enablement-runbook.md#7-hosted-agents-adr-0256).
Then run the doctor from step 5 again, and look at the agent:

```sh
tessera agent list --owner-header FILE --project-id ID
tessera agent status AGENT --owner-header FILE --project-id ID
```

The agent is live when `reported at` is recent and not marked `STALE` (older than 180 seconds).
[Status and list](agent-cli.md#status-and-list) explains the other lines. A recent report shows
that the host is running. It does not show that a model call works; for that, read a run in
`tessera agent log AGENT`.

## Read the result

| Word | Meaning |
|---|---|
| `PASS` | the check was made and found no problem |
| `WARN` | the check was not made, or something needs attention but may be harmless. The hint says which option to add or what to look at |
| `FAIL` | the check found a problem. Correct it and run the doctor again |

Correct the first `FAIL` first: later checks often depend on it. Exit code 0 means that nothing
failed, **even if there are warnings**; 1 that a check failed; 2 that an option is wrong.

For scripts, `--json` prints one object. `hint` is present only when there is one:

```json
{"ok": false, "summary": {"pass": 4, "warn": 7, "fail": 1}, "scope_note": "...",
 "checks": [{"id": "control.live", "status": "fail",
             "message": "Control service not running or refusing connections",
             "hint": "cannot connect; check --control-url and that the control plane is running"}]}
```

Use `id` and `status`; the wording may change. An `id` can occur more than once: `agents.files`
once for each problem, `hosted.agent` once for each agent.

## What to do for each check

| Check | If it is not `PASS` |
|---|---|
| `runtime.python` | install Tessera with Python 3.11 or newer |
| `runtime.packages` | the message names what cannot be imported and the missing module. If that is `mcp`, install Tessera with its `mcp` extra |
| `runtime.environment` | a warning: your shell has the named API-key variable. It matters only if the service's own environment has it too, because the service then refuses to start |
| `state.dir` | pass `--state-dir`. On a failure, run as the service's user, then correct the path, owner or mode |
| `agents.files` | pass `--agents-dir`. On a failure, correct the named file; the code in brackets is the one `tessera agent-run check` prints |
| `agents.manifest` | repeat step 2; for an owner or mode problem, correct the file or its directory, as the hint says |
| `control.url` | use a loopback address, `http://HOST:PORT` |
| `control.live` | start the control plane or correct `--control-url` |
| `control.ready` | wait if it has just started; otherwise read the control plane's log. The message may name a reason |
| `owner.header` | use a file owned by the user who runs the doctor, mode 0600, not a link, with the one line shown above |
| `owner.access`, HTTP 401 | the token is expired, revoked or wrong |
| `owner.access`, HTTP 403 | use an owner's credential, not an agent's; otherwise check its access to the project |
| `owner.access`, HTTP 404 | correct `--project-id`, or use a credential of the project's own organization |
| `hosted.agents` | on a warning that no agent has reported: check `--project-id` and that the service is running. On a warning that 0 agents reported: see the `hosted.agent` lines |
| `hosted.agent` | the message names the agent and says why: it never reported, is `STALE`, paused or killed, or its host could not reach control. The hint gives the next command |
| `runtime` or `control`, without a dot | the check itself failed. Check that the installation is complete |

## What the doctor does not check

- **The service's own credential and environment.** The doctor runs as you, in your shell. The service
  prints `warning: credential_scopes_missing` at start if its credential
  [lacks a scope](agent-tools/tool-access-and-refusals.md#the-hosts-credential) that a profile needs.
- **The tool catalog digest.** The host compares it with control at start and may still refuse with
  `catalog_digest_mismatch`.
- **Placeholders and values.** The files load; it does not check that their `project_id` is the one
  you passed, or that prices and credential references are real.
- **The model.** It makes no model call and does not check a model key.
- **The agent's work.** A healthy agent can still do nothing useful.

If every check passes and the service still does not start, look up its code in
[when the service refuses to start](hosted-agents.md#when-the-service-refuses-to-start).
