# Agent commands for owners and operators

Two commands deal with agents from a terminal:

| Command | What it does | Needs |
|---|---|---|
| `tessera agent` | talks to the [hosted agents](hosted-agents.md) through the control plane: status, messages, questions, log, proposals, pause and stop | a running control plane and your owner credential |
| `tessera agent-run` | runs the agent loop on this computer with a scripted fake model, and checks an agents directory offline | nothing else; no control plane, credential or model |

This page describes how to use both and what they print. What an agent may do is in
[hosted agents](hosted-agents.md). The decisions are
[ADR 0203](decisions/0203-agent-loop-runtime.md) (the loop) and
[ADR 0256](decisions/0256-live-agents-supervisor-talk-surface.md) (the host and the talk commands).
To install and switch on the service, follow the
[enablement runbook](operations/enablement-runbook.md#7-hosted-agents-adr-0256).

## `tessera agent`: talk to hosted agents

Every command except [`doctor`](#check-the-setup-doctor) takes these options. The examples below leave them out.

| Option | Meaning |
|---|---|
| `--owner-header FILE` | required; a file you own, mode 0600, with one line `Authorization: Bearer ...` |
| `--project-id ID` | required |
| `--control-url URL` | default `http://127.0.0.1:8765`; must be a loopback `http://HOST:PORT` address |

Commands that change something also take `--idempotency-key`, `--automation-label` and
`--delegation-ref`. Without a key, each call uses a fresh random one. The two labels only mark who
acted; they grant nothing.

Only an owner credential works. An agent's credential is refused.

### Status and list

```sh
tessera agent list
tessera agent status AGENT
tessera agent status AGENT --format json
```

`list` shows every agent of the project and `status` shows one. Both print text by default;
`--format json` prints the control plane's answer unchanged. Example:

```text
chem-researcher: waiting_owner
  current run: cr-1
  spend today: model 12.5c, compute 100c
  open proposals: 1
  messages not yet read: 0
  waiting: run cr-1 question q-1: Use 3 seeds?
  last run: cr-0 failed (stuck) [harness_stuck]: cut short by the harness, not a result
  pending wake: schedule
  host: bound to principal_host
  reported at: 2026-01-02T12:00:00Z (12s ago)
  next: answer the question: tessera agent answer cr-1 q-1 TEXT
```

Most of this is what the agent's host last **reported**, not a live reading. The pause flag, the
kill flag, the host binding and the unread message count come from the control plane.

| Line | Meaning |
|---|---|
| `AGENT: STATE [flags]` | the reported state: `idle`, `starting`, `running`, `waiting_owner`, `waiting_campaign`, `paused`, `killed` or `control_unreachable` (the host could not read its inbox); `unknown` if there is no report. The flag `paused` means you paused the agent; `killed` means the project's kill switch is on |
| `paused: pause requested; ...` | the agent is paused but still reports `running`: its run is winding down, or the host has not seen the pause yet |
| `current run` | the run it is working on or waiting in; `-` if none |
| `spend today` | model and compute cents today (UTC); `n/a` if not reported |
| `open proposals` | proposed experiments that have not ended |
| `messages not yet read` | your messages the host has not reported reading |
| `waiting: run ... question ...` | a question for you. It stays until the host reports again after your answer; `tessera agent questions` is current |
| `waiting on campaign` * | the campaign a run is parked on, the statuses it waits for and when it gives up |
| `last run` * | how the newest finished run ended. `cut short by the harness` means a guard ended it: too many repeats, a limit, or control out of reach. It says nothing about the research |
| `pending wake` * | why a new run will start |
| `watchdog` | what the watchdog last did; it can pause the agent's campaigns |
| `last reply` | the final text of the newest finished run that had one. This is a claim, not evidence |
| `actions I took` | what the agent did to its own campaigns, refusals included |
| `host` | the principal the agent's name is bound to. `last report from` appears when another principal, or an unbound one, sent the last report |
| `reported at` | time and age of the report. `STALE` appears when it is more than 180 seconds old; a healthy host reports about once a minute even when nothing changes |
| `next` | the one most useful thing to do now |

Lines marked * appear only in `status`, because `list` returns a summary. Optional lines are left
out when there is nothing to show.

The `next:` line takes the first case that applies:

1. The agent never reported: bind a host, or check that the bound host is running.
2. The report is stale: check that the host is running.
3. The kill switch is on.
4. A question is waiting: answer it.
5. The agent is paused: resume it when you are ready.
6. The last run failed, ran out of budget or was cut short: read its log. (`status` only.)
7. Proposals are open: review them.

If none applies there is no `next:` line. The suggested command leaves out `--owner-header`,
`--project-id` and `--control-url`; add them, and replace words in capitals such as `TEXT`.

### Messages, questions and proposals

```sh
tessera agent say AGENT "Prefer the smaller dataset."
tessera agent questions
tessera agent answer RUN_ID QUESTION_ID "Yes, three seeds."
tessera agent proposals --agent AGENT --state submitted
tessera agent proposals --export md
tessera agent proposal show PROPOSAL_ID
tessera agent approve PROPOSAL_ID --expected-spec-digest DIGEST
```

- `say` wakes the agent. The text is data: it cannot approve anything, raise a cap or add a tool.
- `questions` lists the open questions. A question can be answered once; a second answer is
  refused with status 409.
- `proposals` lists the experiments the agents proposed. `--export md` or `jsonl` prints one line
  for each.
- `approve` is the ordinary owner approval of the proposal's campaign. Read the campaign first and
  pass the spec digest you reviewed.

These commands print JSON, except `--export md`.

### Pause, stop and host

```sh
tessera agent pause AGENT --reason "maintenance"
tessera agent resume AGENT
tessera agent stop AGENT
tessera agent host AGENT --principal-id PRINCIPAL_ID
tessera agent renew-host AGENT --hours 24
```

`pause` prevents new runs until `resume`. `stop` ends the open runs, but not the campaigns they
started. Both record a request; the next status shows whether the host acted on it. `host` binds
the agent's name to one host principal, and `host AGENT --release` frees the name. `renew-host`
extends the bound host's credential, to at most 24 hours from now.

### Log

```sh
tessera agent log AGENT
tessera agent log AGENT --run RUN_ID --tail 20
tessera agent log AGENT --follow
tessera agent log AGENT --json
```

Each line is one reported step: time (UTC), run, step number and text. The command reads the whole
reported log, however many pages it has, and then ends.

| Option | Effect |
|---|---|
| `--run ID` | only this run |
| `--tail N` | only the newest N lines of what is already there. With `--follow`, later lines are all printed |
| `--follow` | keep printing new lines until you press Ctrl-C |
| `--poll-seconds S` | how long to wait between polls, and before a retry; default 5 |
| `--json` | one JSON object per line, with the text as reported |

With `--follow`:

- After a failure that may pass (status 502, 503 or 504, a timeout, or no connection) it tries
  again, up to 5 times in a row, and says so on stderr. The sixth failure in a row ends the command
  with exit code 1. A success resets the count.
- Any other refusal, such as an expired credential, ends it at once.
- Ctrl-C ends it with exit code 130.

Without `--follow` nothing is retried.

If stderr says `the log cursor did not advance; later entries may be missing`, the control plane
returned the same position twice. The lines printed are real, but there may be more.

A wrong agent name is **not** an error here: the log is empty and the exit code is 0. Check the
name with `tessera agent list`.

### Check the setup: `doctor`

```sh
tessera agent doctor
tessera agent doctor --owner-header FILE --project-id ID
sudo /opt/tessera/venv/bin/tessera agent doctor --offline --agents-dir /etc/tessera/agents
tessera agent doctor --offline --agents-dir ./agents --trusted-uid "$(id -u)" --json
```

`doctor` looks for the usual reasons why a hosted agent does not work. It changes nothing and sends
only GET requests. All options are optional; without one, its checks are a `WARN` "not checked".
`python -m tessera_control.agent_doctor` does the same.

| Checks | Look at | Need |
|---|---|---|
| `runtime.*` | Python version, installed modules, and API-key variables in your shell (a warning: they stop a service that has them) | |
| `state.dir` | the host's state directory exists and this user may write to it | `--state-dir DIR` |
| `agents.files` | the [agents directory check](#check-an-agents-directory) | `--agents-dir DIR` |
| `agents.manifest` | `platform-agent-manifest.json`: file safety, and that the host can load it | `--agents-dir DIR` or `--manifest FILE` |
| `control.*` | the control plane is running and ready | |
| `owner.*` | the header file is private, and control accepts it as an owner credential | `--owner-header FILE`, `--project-id ID` |
| `hosted.*` | agents that never reported, are `STALE`, paused or killed; a warning when none is working | the same |

Each line is `PASS`, `WARN` or `FAIL`, the check and a message, with a `hint:` below a warning or
failure. `--timeout SECONDS` is a deadline for each whole request (default 5) and `--offline` skips them all. Exit
code 0 means nothing failed, although there may be warnings; 1 that a check failed; 2 wrong usage.

Run it as a user who may read the files: root for `/etc/tessera`. The owner header file must belong
to the user who runs the command, so check the two in separate runs.

The checks run as you and see your shell's environment, not the service's. They do not verify the
service's own credential, the tool catalog digest or a model. Tokens, file contents and variable
values are never printed.

For a walk-through from an empty directory to a live agent, and what to do for each check, see
[Set up and verify a hosted agent](agent-onboarding.md).

### When a call fails

A failed call prints one JSON object on stderr and exits 1. When the control plane answered, the
object holds its `status` and `body`; when it could not be reached, an `error` and its `kind`. Both
have a `hint`:

```json
{"error": "Control service not running or refusing connections", "hint": "cannot connect; check --control-url and that the control plane is running", "kind": "refused"}
```

| Status or `kind` | What the hint tells you |
|---|---|
| 400, 422 | a parameter is invalid: check required fields, digests and IDs |
| 401 | the token in the owner header file is expired, revoked or wrong |
| 403 | this credential has no access to the project |
| 403 with code `owner_route_denied` or `automation_label_not_owner` | this is an agent's credential; use an owner's |
| 404 | check the project, agent name, run ID or proposal ID |
| 409 | the state does not allow it, for example the question is already answered |
| 429 | too many requests; wait |
| 502, 503, 504 | the control plane is unavailable or restarting; retry |
| other 5xx | an internal error; read the control plane's own log |
| `timeout` | no answer in time; check the address and the control plane |
| `refused`, `unreachable` | no connection; check the address and that the control plane is running |
| `bad_body` | the answer was not readable; the address may belong to another program |

A write that timed out may still have happened. Repeat it with the same `--idempotency-key`. If you
passed none, the timeout message names the key that was used.

Problems found before any call have only an `error`: an unusable header file or address exits 1, and
an invalid option such as `--tail 0` exits 2.

### Text from an agent is not trusted

An agent can put any text in its log, replies and questions. Text output removes terminal escape
sequences, control characters and characters that reverse the reading direction, and keeps each
entry on one line. An agent cannot clear your screen or fake a second line. IDs in a `next:`
command are quoted for the shell.

This makes the text safe to display, not true. JSON output keeps the text as reported, with such
characters escaped; be careful if you decode it and print it yourself.

## `tessera agent-run`: try the loop on this computer

These runs use a scripted fake model. They cost nothing, contact nothing and are marked
`synthetic`. Tools that need the control plane are refused.

```sh
cat > script.json <<'JSON'
[{"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Use 3 seeds?"}}]},
 {"text": "Done."}]
JSON
tessera agent-run start --state-dir ./runs trial-1 --fake-script script.json \
  --goal "Try the loop" --tool ask_owner
tessera agent-run show --state-dir ./runs trial-1
```

| Command | What it does |
|---|---|
| `start` | start a run, or resume one when given the same arguments |
| `list`, `show`, `log` | read runs; `log` checks the stored log as it reads |
| `answer RUN_ID QUESTION_ID TEXT` | record an answer. With `--fake-script` it also resumes the run |
| `stop` | ask one run to stop |
| `kill` | create the kill marker file, which ends every run |
| `replay` | run it again from its log and compare |
| `proposals` | read the local proposal log |
| `check` | check an agents directory; see below |

All but `check` need `--state-dir DIR`.

**Next steps.** `show` and `answer` include `next_steps`: what to do now, with the command. Replace
the words in capitals, such as `ANSWER` and `SCRIPT.json`.

**Kill marker.** `list` and `show` report `kill_engaged`. When it is true they also give the path of
the marker file (`kill_marker`) and a `kill_hint`. Until you delete that file, every run you start
or resume ends as `killed`. No command deletes it.

**Stop on a finished run.** `stop` on a run that has already ended records nothing and says so:
`already_ended` is `true`, and `stop_requested` and `observed` are `null`. Otherwise `already_ended`
is `false` and those two fields describe the recorded stop.

**A missing state directory.** Read commands (`list`, `show`, `log`, `proposals`, `replay`), `stop`
and `answer` do not create a missing `--state-dir`. They fail with `state_dir_missing` and exit 1;
only `start` and `kill` create it.

**Errors.** An expected problem prints one JSON object on stderr and exits 1:

```json
{"code": "state_dir_missing", "error": "The state directory none does not exist.", "hint": "Check --state-dir; `tessera agent-run start` creates it."}
```

Use `code` in scripts; the wording of the other two may change. A Python traceback means a defect
in Tessera; please report it.

### Check an agents directory

```sh
tessera agent-run check --agents-dir /etc/tessera/agents
tessera agent-run check --agents-dir ./agents --trusted-uid "$(id -u)"
tessera agent-run check --agents-dir ./agents --trusted-uid "$(id -u)" --format json
```

This finds mistakes in [profile and policy files](hosted-agents.md#files) before you start the
service. It reports all problems at once, changes nothing and opens no connection. Exit code 0
means no problem was found, 1 that there is at least one.

```text
Agents directory agents
FAIL  lone.json: has no matching policy lone.policy.json; not hosted [orphan_profile]
FAIL  chem
      chem.json: unknown agent profile fields: bogus [profile_invalid]
Result: problems found
Note: Offline check of local profile and policy files only. It does NOT verify credentials, the tool catalog or its digest, or that the control plane is reachable.
```

It checks that:

- every `<agent>.json` has its `<agent>.policy.json`, and the reverse. The host skips a file
  without its partner. Other JSON files, such as the tool manifest, are listed as `skip`;
- each file is valid JSON with known fields and valid values. Unknown keys are named; values are
  never printed;
- the agent name matches the file name, and both files name the same project;
- the directory and the files are not symbolic links, not writable by group or others, and owned by
  the trusted user;
- the script of a `"provider": "scripted"` agent passes the same checks and loads.

The host accepts files owned by root only, so that is the default here too. For a copy you own, pass
`--trusted-uid "$(id -u)"`. A pass with that option does not mean that the host will accept the
ownership.

The check does **not** verify credentials, the tool catalog or its digest, or that the control
plane can be reached. The service can still refuse to start for one of those reasons.

## Messages when a file or service is refused

**Policy files.** An error about a policy file names the unknown keys and lists the allowed ones,
for example `unknown caps: foo (allowed: compute_cents_per_campaign, ...)`. Values are not shown.

**Services.** The reasoning and A2A services print
`Tessera service startup blocked (<code>); inspect private references and profile.` and exit 78.
The code names the check that failed, for example `api_key_environment_present`. Without a code the
cause was unexpected, and its details are withheld because they could contain private data. The
hosted agents service has its own message; see
[when the service refuses to start](hosted-agents.md#when-the-service-refuses-to-start).

## Troubleshooting

| You see | Do this |
|---|---|
| `cannot connect` | start the control plane, or correct `--control-url` |
| `Owner header must be a private regular file owned by you` | `chmod 600 FILE`; use the file itself, not a link to it |
| `no agents` | nothing has reported in this project and you have addressed no agent; check `--project-id` and the service |
| `never reported` | check the agent name, then the binding (`tessera agent host`), then the service |
| `STALE` | check the service with `systemctl status tessera-agents.service`; also check that the host's credential has not expired, and renew it with `tessera agent renew-host AGENT` before it does |
| `paused` long after `resume` | the host has not reported since; look at the age in `reported at` |
| the log is empty | check the name with `tessera agent list`, and leave out `--run` |
| `last run ... cut short by the harness` | read the end of its log: `tessera agent log AGENT --run RUN_ID --tail 20` |
| `check` says `untrusted_owner` | pass `--trusted-uid "$(id -u)"` for your own copy; on the host, make root the owner |
| `check` passes but the service refuses to start | the check is offline; look up the code in [hosted agents](hosted-agents.md#when-the-service-refuses-to-start) |
| local runs all end `killed` | delete the file shown as `kill_marker` by `tessera agent-run list` |
