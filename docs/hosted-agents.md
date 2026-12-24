# Hosted agents

A **hosted agent** is a named agent that Tessera itself runs, in one always-on service
(`tessera-agents.service`). It wakes on an event or a schedule, works towards a standing goal with
an allowlist of tools, and stops. It can submit campaigns within caps set by the operator. It
cannot approve them.

To set one up and check it step by step, start with
[Set up and verify a hosted agent](agent-onboarding.md).

This page describes v0.153.0 and later. To install the service, follow
[the agent platform guide](../deploy/remote-agent-platform/README.md#talking-to-the-agents). The
decisions behind it are [ADR 0203](decisions/0203-agent-loop-runtime.md) (the loop),
[ADR 0256](decisions/0256-live-agents-supervisor-talk-surface.md) (the host) and
[ADR 0281](decisions/0281-agents-operate-their-own-campaigns.md) (operating its own campaigns).

## Which agent do I have?

Tessera has several things called an agent or a loop. They are separate programs.

| | Who runs the model | Started by | Use it for |
|---|---|---|---|
| **Hosted agent** | Tessera, in `tessera-agents.service` | an event or a schedule | an agent that keeps working on one project |
| **MCP-enrolled agent** | your own client | you | directing Tessera from your own tool ([MCP client contract](mcp-client-contract.md), [supervised loop](supervised-loop.md)) |
| **One-shot reasoning service** | Tessera, in `tessera-reasoning` | a person, by hand | one bounded, receipted reasoning run ([runtime](remote-reasoning-runtime.md)) |
| **Standing loop** | nobody by itself; it is a library | the program that embeds it | review jobs and stuck-work offers ([ADR 0085](decisions/0085-standing-agent-loop-and-auto-created-research-jobs.md)) |
| **Local agent run** (`tessera agent-run`) | a scripted fake provider only | a person | testing the loop without a model |
| **Autonomy session** | nobody; no model is called | an agent over the API | recording a preparation plan ([bounded autonomy](bounded-autonomy.md)) |

Do not run `tessera-reasoning.service` and `tessera-agents.service` at the same time with the same
project's agent token.

## Files

`/etc/tessera/agents/` holds two files per agent and one shared file. All must be owned by root
and not writable by group or others. The agent cannot change them.

| File | Holds |
|---|---|
| `<agent>.json` (profile) | goal, tool allowlist, run limits, schedule, model |
| `<agent>.policy.json` (policy) | spend and concurrency caps, sealed scopes, an optional delegation |
| `platform-agent-manifest.json` | the tool list, written by the command below |

Regenerate the manifest with every upgrade, as root and with the new release:

```sh
tessera mcp manifest --agent-view --out /etc/tessera/agents/platform-agent-manifest.json
```

For each agent, the host compares the tools in its profile with those control offers. Additions are
accepted. A change that breaks a tool refuses only the agents that use it (`toolset_refused`), with
codes such as `tool_removed` and `tool_input_changed` in the service log: see
[tool compatibility](agent-reliability.md#tool-compatibility).

### Profile limits

| Field | Default | Highest |
|---|---|---|
| `max_steps` | 24 | 64 |
| `max_duration_seconds` | 1800 | 3600 |
| `budget_cents_per_run` | 50 | 500 |
| `schedule_hours` | 6 | 168 |
| `schedule_minutes` | not set | 10080 |

Set `schedule_hours` or `schedule_minutes`, not both. The shipped `chem-researcher` template sets a
run budget of 200 cents. A live profile must give a run at least twice its per-call ceiling
(`max_cost_cents_per_call`): with less, a run could stop after one call, so the host refuses to
start (`run_budget_below_two_calls`). Scripted and disabled profiles are not checked.

`"live_model": true` runs a real model. `"provider": "scripted"` plays a script instead, at no
cost ([ADR 0338](decisions/0338-scripted-provider-for-hosted-agents.md)); such runs are marked
`synthetic`. With `live_model` false and no script, the service runs but every model step is
refused with `provider_not_enabled`.

### Policy caps

| Cap | Refusal code |
|---|---|
| `model_cents_per_day` (includes the full budget of review jobs) | `agent_cap_model_day` |
| `compute_cents_per_campaign` | `agent_cap_campaign` |
| `compute_cents_per_day` (UTC) | `agent_cap_compute_day` |
| `compute_cents_per_week` (ISO week, UTC) | `agent_cap_compute_week` |
| `max_live_campaigns`, `max_concurrent_stages` | `agent_cap_concurrency` |

These caps only narrow. Project budgets, model spend limits, approvals and provider limits still
apply after them. If the policy state cannot be read, the call is refused
(`agent_policy_unavailable`).

## What wakes an agent

- a message from the owner (`tessera agent say`);
- an owner's answer to a question whose run has already ended;
- one of its own campaigns being approved, blocked, finished, failed, stopped or cancelled, once
  for each change;
- the schedule, counted from the last wake.

A wake starts a **new** run. Wakes that arrive while a run is active, or while the agent is paused,
are merged into one that starts later. A run that has ended is never run again.

While a run is parked in `waiting_campaign`, the schedule and news of the campaign it waits for
start nothing: the parked run gets the news, and a scheduled check-in starts once it has ended.
Your message or answer, or news of another campaign, still starts a run beside it. A campaign
status that the model already saw from `wait_for_campaign` does not wake the agent again.

The unit polls every 15 seconds (`--poll-seconds 15`). Do not lower this to make an agent react
faster to a campaign; use `wait_for_campaign` as described below. After repeated failures to reach
control, retries slow down to at most one a minute. An unchanged status is reported once a minute.

## Run states

| State | Meaning |
|---|---|
| `running` | working, or resumable after a crash |
| `waiting_owner` | asked a question with `ask_owner`; resumes when you answer |
| `waiting_campaign` | parked by `wait_for_campaign`; resumes when the campaign reaches a watched status or the wait ends |
| `completed` | ended normally; its final text is its reply to you |
| `budget_exhausted`, `step_limit` | reached a cap |
| `stopped`, `killed` | ended by a person or a kill switch |
| `failed` | ended with a code, such as `stuck` or `wall_clock` |

For retries, parked states and wake delivery, see
[reliability of hosted agent runs](agent-reliability.md).

`wait_for_campaign` is offered automatically when the profile allows `tessera_get_campaign`. It
takes one of the agent's own campaigns and waits up to an hour, but never longer than the run time
left. Waiting counts as run time and uses no model calls. A campaign that has ended or is `blocked`
always ends the wait, whatever statuses the agent asked for. For a longer campaign the agent should
end its run; it will be woken.

The host reads the campaign while the run is parked. The run log gets a `campaign_wait_read` row
when a read finds another status or a refusal, and one for the read that ends the wait. Polls that
find nothing new are only counted, in the next row's `reads`; a restart of the host loses that
count.

A wake about a campaign, and the answer of `wait_for_campaign`, name the `failure_origin` of the
newest failure (`infrastructure`, `workload`, `spec`, `platform_bookkeeping` or `unknown`) and the
state of the platform's own infrastructure retry: `eligible`, `active` or `none`, with the reason.
While such a retry is eligible or active, the loop refuses the agent's re-run of that campaign, and
a new campaign that repeats the retried stage's work, with `infra_retry_in_place`. Other new
campaigns are not affected. A retry that cannot start because the campaign is `blocked` or paused
is not reported and causes no such refusal; it is reported again once the campaign moves on.

The agent's status response (the JSON the API returns) has these fields:

| Field | Holds |
|---|---|
| `waiting_campaigns` | each parked run: `run_id`, `campaign_id`, the statuses it waits for (`until`) and `deadline_at` |
| `last_run_outcome` | the newest run that ended: `run_id`, `state`, `code` and `harness_code` |
| `harness_code` | the last run's `harness_code`, or null |

`harness_code` is set when a guard of the loop ended the run: `harness_stuck`, `harness_budget` or
`control_unreachable`. Read these as "the run was cut short", not as a research result.

## What the model sees

- **A versioned system prompt.** Each run records its prompt version and keeps it when resumed.
  From v0.153.0 on, a host that does not know a run's version ends that run as `failed` with
  `system_prompt_unknown`. Let open runs end, or stop them, before you roll a host back.
- **Bounded requests.** A tool result over 16 KB is cut and marked in the request, and older turns
  are summarised when the request nears its limit. After the first call of a run the host uses the
  provider's own token count to judge that, with a margin. The run log keeps everything in full,
  and `sent_request_sha256` in each live model call's row is the digest of the request as sent.
- **A bounded opening.** Program notes and memory take at most 16 KB each. Longer values are cut
  and marked `truncated`; notes and keys left out are counted (`older_notes_omitted`,
  `omitted_keys`). With `read_memory` in its profile, an agent can read the rest: one `key`, one
  `agent`'s keys, or page by page (`after`, from the last answer's `next_after`).
- **Bounded, mirrored memory.** A project holds at most 200 memory keys on a host. A new key past
  that is refused with `memory_key_cap`; an update of a held key is always taken. The host mirrors
  its agents' memory and notes with its reports, and only the owner reads them:
  `GET /projects/{id}/agent-memory` (filters `kind=memory|notes`, `agent`, `key`), or the MCP tool
  `tessera_agent_memory` of a server started with `--agent-talk-tools`. Upgrade the control plane before the host: an older one refuses a report that carries them.
- **Messages as data.** Owner messages and campaign updates are framed as data. They cannot grant
  a permission, raise a cap or change the tools.

Before each call the host reserves an estimate of its worst case: the input, plus a full-length
answer, at your pinned prices. The estimate is meant to err high, but it is not a bound. A run can
pass its budget by less than one per-call ceiling.

## What it may and may not do

It may, through the tools in its profile:

- read its project's campaigns, results and memory (`read_memory`), and write notes and memory;
- read program documents and outcome ladders (`tessera_list_program_documents`,
  `tessera_read_program_document`, `tessera_program_document_sections`,
  `tessera_read_outcome_ladder`), where the control plane serves their routes. The standard control
  plane does not yet: there the tools are listed as unavailable, and a host whose profile names one
  refuses to start (`refused`);
- validate and submit campaigns within its caps;
- pause, resume, cancel, or lower the concurrency of **its own** campaigns, and re-run stages that
  failed for infrastructure reasons, at most six operations per campaign per hour;
- expand a wave as a **dry run** (`tessera_expand_campaign_wave`), when the profile lists it;
- ask you a question, and start one level of subtasks.

It may not:

- approve a campaign, including through a delegation (the [delegated approver](delegated-approver.md)
  is a separate service);
- submit a wave: `tessera_submit_campaign_wave` is not available to a hosted run, because its
  compute caps are charged on single submissions only. It submits the expanded specs one by one;
- raise a cap, a budget or a concurrency limit;
- touch another agent's or a person's campaign (`not_own_campaign`);
- use holdout or scorer tools, or anything its policy lists as sealed (`sealed_partition`).

A watchdog also runs while the agent has live campaigns. It makes no model calls. It can pause the
agent's campaigns, and today it can do so only when the host runs short of memory or swap.

## Talking to it and stopping it

All commands are for the owner and take `--owner-header FILE --project-id ID`:

```sh
tessera agent status chem-researcher
tessera agent say chem-researcher "Propose one comparison for the open question."
tessera agent questions
tessera agent answer RUN_ID QUESTION_ID "Use the smaller dataset."
tessera agent log chem-researcher --follow
tessera agent pause chem-researcher --reason "maintenance"
tessera agent stop chem-researcher
```

- `pause` prevents new runs until `resume`.
- `stop` ends the open runs. Running campaigns are not cancelled.
- The project kill flag, or the file `/var/lib/tessera-agents/agent-loop.kill`, stops every agent.

`tessera-health-check-agents.timer` is an optional probe that fails when the service is down. It does
not find one that hangs: see [service health and alerts](operations/health-and-alerts.md).

## When the service refuses to start

It prints `tessera-agents: start refused (<code>)` and exits 78, and the unit does not restart. This
happens when something all agents share is unusable, or when no agent is configured:

| Code | Fix |
|---|---|
| `owner_credential_refused` | the credential belongs to the owner or a person; see [below](#owner_credential_refused) |
| `no_agents_configured` | add a profile **and** a policy file for the same agent name |
| `api_key_environment_present` | remove the API key from the service's environment variables |
| `refused` | the cause has no short code: check that `platform-agent-manifest.json` is valid and has the right owner and mode |

If no agent at all can be hosted, the service also exits when one of them was refused for a reason
other than its profile file, policy file or tools, such as a missing model credential or
`call_ceiling_below_full_answer`. The code is then that agent's.

### `owner_credential_refused`

Agent-side processes check at start whose credential they hold. If it belongs to the owner or to a
person, they exit 78 before any work starts. The hosted-agent service prints
`tessera-agents: start refused (owner_credential_refused)`; the A2A peer, the submit runner and the
stuck-loop runner print `<program>: configuration error (owner_credential_refused)`. Point the service at its own
enrolled agent credential, never at `owner.header`; see [setting up a hosted agent](agent-onboarding.md).

`agent_token_unverified` means that control did not confirm an agent credential: check that control is
running and that the token is current. `agent_token_missing` means that no token was given.

## When one agent is refused

A bad profile, policy or tool list refuses only that agent. The others run, and the refused one is
tried again every 60 seconds. The service log has a line
`tessera-agents: <agent>: profile_refused (<code>)` or `toolset_refused (<code>)`:

| Code | Fix |
|---|---|
| `tool_removed`, `tool_input_changed` and other `tool_` codes | see [tool compatibility](agent-reliability.md#tool-compatibility) |
| `catalog_digest_mismatch` | control did not list its tools for comparison; use the same release for control and the host, and regenerate `platform-agent-manifest.json` with it (`tessera deploy-upgrade` does it when the agent host is in its plan; see [deploy upgrade](deploy-upgrade.md#every-service-runs-the-installed-release)) |
| `catalog_digest_unverified` | control did not confirm the tools; check that it is running and that the credential is valid |
| `call_ceiling_below_full_answer` | the per-call ceiling cannot pay for a full answer at your pinned prices; raise `max_cost_cents_per_call` or lower `max_output_tokens_per_call` |
| `run_budget_below_two_calls` | a live profile's `budget_cents_per_run` is below twice its `max_cost_cents_per_call`; raise the first or lower the second |
| `refused` | the cause has no short code: check file ownership and mode, and that the profile and policy are valid |

See [an agent that is refused](agent-reliability.md#an-agent-that-is-refused).

## Evidence limits

The loop, host, caps and wakes are covered by tests with scripted or fake models and an in-process
control plane ([agent loop evals](agent-loop-evals.md)). These tests do not show that a live model
does useful research, or that the units work on your host. A hosted agent's reply is a claim; use
campaign receipts and [research records](research-human-records.md) as evidence.
