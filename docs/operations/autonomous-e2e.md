# Autonomous agent end-to-end checks

Two synthetic checks of a hosted agent working on its own. Neither calls a model or spends money.

| | Tier 1 | Tier 2 |
|---|---|---|
| Where | `tests/test_autonomous_rounds_e2e.py` | `dev/offplatform_live/run.py` |
| Shows | the research rounds: waves, delegated approvals, caps, wake-ups | an outside client talking to a hosted agent, and a supervisor restart |
| Runs in | one process, with simulated time | separate local processes over HTTP and stdio, in real time |
| Model | scripted | scripted |
| Containers | a stand-in that computes a formula | none: no campaign is submitted |
| Default test suite | yes | only its plan, refusals, cleanup and report (`tests/test_offplatform_live_harness_structure.py`) |

Run the commands from a checkout, with the package installed with its `dev` and `mcp` extras
([contributing](../../CONTRIBUTING.md)).

## Tier 1

```sh
python -m pytest -v tests/test_autonomous_rounds_e2e.py
```

| Item | What must hold |
|---|---|
| T1 | one run makes at least eight model calls on a budget of four times the per-call ceiling, and its recorded spend matches; the live provider's build check refuses a budget below two calls |
| T2 | one validation returns all three defects of a bad spec, and the corrected spec submits |
| T3 | one wave expansion gives every arm and seed, submitted spec by spec |
| T4 | every campaign inside the delegation is approved without a person; one cent over is escalated |
| T5 | an agent cannot approve its own campaign, at any layer |
| T6 | two stages run at the same time |
| T7 | a killed container is retried in the same campaign under its original approval, and the failure's origin is recorded |
| T8 | the agent wakes within two ticks of a wave ending, and reads it in at most two calls |
| T9 | the owner reads the agent's memory and notes through control, and a later run reads them back |
| T10 | each round follows from the metrics of the one before |
| T11 | the daily compute cap refuses the fourth round, and the agent stops |
| T12 | a minute without control delays the round and changes nothing else |
| T13 | every run log verifies and replays |
| T14 | an idle agent writes at most once a minute |

All fourteen items are covered, T7 and T9 included. In T7 the stand-in container reports exit code
137 once; the retry, the recorded origin and the receipt are the platform's own. T9 reads the control
route; the MCP tool for the same read is tested in `tests/test_agent_memory_control_read.py`.

T1, T2 and T4 are covered only as far as the platform goes. For T1, the check exists in the live
provider, but the agent supervisor does not pass the profile's `budget_cents_per_run` to it. A hosted
profile whose budget is below two calls is therefore **not** refused at load today. The coded problems of T2 are checked in the
HTTP answer; the model itself is shown only the answer's code and detail. An escalation in T4 can be
read by the submitting agent, but does not wake it.

The model prices in Tier 1 are made up. The supervisor's loader refuses a script with a cost, so the
harness adds the prices after the load, and they are recorded only in an in-process synthetic ledger.
Round 1 uses three seeds per arm; rounds 2 and 3 use one seed per arm, to keep the test short.

## Tier 2

### Check the structure (default)

```sh
python dev/offplatform_live/run.py
python dev/offplatform_live/run.py --format text
```

This loads the services' entry points and the scripted profile through the platform's own loaders
and prints the plan. It starts no process, opens no connection and costs nothing.

### Run it, scripted ($0)

```sh
python dev/offplatform_live/run.py --run
```

It takes about a minute and a half, and needs Linux and either root or unprivileged user namespaces
(`unshare --map-root-user true` must succeed): the supervisor and the approver read only files owned
by root. Without them the run is refused before anything starts.

It starts `tessera serve` on a free loopback port with a new database, the agent supervisor,
`tessera-mcp --agent-talk-tools` and the delegated approver, each with its own credential:

| Credential | Kind | Used by |
|---|---|---|
| owner | root owner | the harness, to issue the others and sign a delegation |
| peer | a person's session | the off-platform client, through `tessera-mcp` |
| approver | agent, `campaign:decide_delegated` and `loop:pause` | the delegated approver |
| host | agent, `campaign:read` and `loop:pause` | the agent supervisor |

**The peer has the owner's authority over the agent.** The talk tools admit only an owner or a
person's session, so an outside agent that uses them acts for that person. The run also checks that
the approver's agent credential is refused there. Give a session only to a client you trust.

The peer sends a message, sees the run, answers its question, reads the log and stops a second run.
Then the supervisor is stopped for 65 seconds, longer than its 60-second heartbeat, so an unchanged
`reported_at` means that the host is down. After the restart, `reported_at` must advance and the
message sent meanwhile must run. `--stale-seconds` changes the wait; below 60 the report says
`"outlasted_heartbeat": false`, and the wait then does not tell a stopped host from an idle one.

The JSON report has `"synthetic": true` and one entry per step. Its `status` is `passed` only if
every step passed. `spent_cents` is the sum of the costs in the agent's log over all three runs; a
cost above zero fails the run, and `null` means that the spend could not be established. Processes and state are removed at
the end, also after a failure, Ctrl-C, a `kill` or a closed terminal. Further signals do not cut the
cleanup short. A `kill -9` of the harness itself skips it, and leaves the services running.

| Exit status | Meaning |
|---|---|
| 0 | the plan was printed, or every step passed |
| 1 | a step of the live run failed; `error` says which check |
| 2 | refused: arguments, structure or a missing prerequisite |
| 130 | interrupted; the message says whether processes and state were removed, or what was left |

### Genuine model: plan only

```sh
python dev/offplatform_live/run.py --genuine-model --confirm spend-up-to-50c
```

N is a whole number of cents from 1 to 5000. Without an exact `--confirm` the command is refused.
With it, the command prints the plan and the ceiling, and spends nothing. **A genuine-model run is
not implemented:** adding `--run` is refused. It would need an operator's model profile, API key
credential and recorded admission, which a throwaway project does not have.

## What these checks do not show

- That a live model does useful research, or that a provider works. Model and metrics are synthetic.
- Approval of a whole wave. A hosted agent expands a wave as a dry run and submits each campaign on
  its own, and each campaign needs its own approval ([campaigns](../campaigns.md)).
- Approvals in Tier 2. The approver starts and completes one tick there, with nothing to approve.
- That the service units work on your host. See [hosted agents](../hosted-agents.md) and
  [delegated approver](../delegated-approver.md).
