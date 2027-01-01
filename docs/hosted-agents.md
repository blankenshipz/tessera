# Hosted agents

A **hosted agent** is a named agent that Tessera itself runs, in one always-on service
(`tessera-agents.service`). It wakes on an event or a schedule, works towards a standing goal with
an allowlist of tools, and stops. It can submit campaigns within caps set by the operator. It
cannot approve them.

To try one on your own computer, without a model, follow
[your first agent with owner inbox guardrails](first-agent-with-owner-inbox.md).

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
| `<name>.json` (module manifest, optional) | read-only tools of a research module, for the profiles that name it |

Regenerate the manifest with every upgrade, as root and with the new release:

```sh
tessera mcp manifest --agent-view --out /etc/tessera/agents/platform-agent-manifest.json
```

For each agent, the host compares the tools in its profile with those control offers. Additions are
accepted. A change that breaks a tool refuses only the agents that use it (`toolset_refused`), with
codes such as `tool_removed` and `tool_input_changed` in the service log: see
[tool compatibility](agent-reliability.md#tool-compatibility).

Tools also need scopes on the host's credential. After an upgrade that adds tools, an older credential
can lack them: the host prints `warning: credential_scopes_missing` and still runs. See
[the host's credential](agent-tools/tool-access-and-refusals.md#the-hosts-credential).

### Module manifests

A profile can name module manifests, by file name without `.json`:

```json
"module_manifests": ["trading-evidence-manifest"],
"tools": ["tessera_status", "tessera_trading_secmaster_universe", "stop"]
```

Copy the file from `docs/agent-tools/` to `/etc/tessera/agents/`, with the same owner and mode as a
profile. `trading-evidence-manifest.json` describes the read-only Trading tools: security master,
research views, paper seasons and archive status.

- Naming a manifest gives nothing by itself. The agent gets only the tools that `tools` also lists.
- The host takes only free reads from a manifest. It refuses the whole file if any entry writes,
  names an order, broker or live path, or is a tool no hosted agent may hold.
- An unknown, unsafe or malformed manifest refuses that agent only (`profile_refused`).

**Not usable yet with the standard control plane.** It lists the Trading tools but does not let a run
call them, so an agent that lists one is refused with `toolset_refused`
(`catalog_digest_unverified`).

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

Agents run at the same time, each in its own thread. While one is in a long run, the host still
reports for it and for the others, takes in their messages and passes on stops. Each agent has at
most one working run. Caps hold across runs that work at the same time.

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

### What the clients show

The agents view of Desktop, Remote Web and Mobile puts these states in words. For each agent it shows:

- **Involvement**: the effective [level](involvement-levels.md) for this agent, and why it is lower
  than the one you set. The list reads it for the first 12 agents; open any other agent to see it. The
  opened agent also shows the level its host last applied, if the host reports one.
- **The state, and why the agent waits**, with what is safe to do. Every waiting run counts, also while
  another run works, after the last runs failed or after a host error. An agent host older than this
  version names only one waiting run. The clients then warn when others may wait, and why.
- **A warning** when the host has never reported, or not for more than 3 minutes.

| You see | What to do |
|---|---|
| **A question waits for you** | Answer it there or in the [owner inbox](owner-inbox.md) |
| **A request was sent and its outcome is unknown** | Nothing to approve or repeat. The host asks about the same request until the answer is definite. Before you ask for the same work again, check the campaign list or the outside service. A stop does not settle the request |
| **Another run waits, and the reason was not reported**, or **Other waiting runs may not be shown** | One of these runs may have sent a request whose outcome is unknown. Read the log, and check the campaign list or the outside service before you ask for the same work again. Update the agent host to see every run |
| **The last runs failed** | Read the log and fix the cause. An earlier run may have done part of the work, so check before you ask for it again |
| **This agent is paused** | Resume it when it may go on |
| **The pause request is recorded, but the agent is not paused** | Someone resumed the agent after your first request, whose reply was lost. Request the pause again if you still want it |
| In the log: **At this point it was uncertain whether a request ... had taken effect** | Look for a later entry that settles it. Until there is one, do not repeat the work |
| In the log: **A guardrail refused a step** | The run read [outside content](mcp-connectors.md#after-an-agent-reads-external-content), so it may not change platform records. No client can approve that. Check the change and make it yourself if you want it |

If the reply to **Stop open runs** is lost, request it again. Each attempt is a new request for the
runs the host last reported as open, so it also covers runs that started after the first one.

The status does not report guardrail refusals, so they show only once the log is read. The log lines and
the complete agent record keep the original codes.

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
| `parked_runs` | every parked run, unknown outcomes first: `run_id`, `state` and `parked_since` (null for a question, a campaign or a pause). An entry that cannot be read has a null `state`. The field is null when the host does not report it, so other runs may wait |
| `last_control` | your newest pause, resume or stop request: `cursor`, `kind` (`paused`, `resumed` or `stop_requested`) and `recorded_at`; or null |
| `last_run_outcome` | the newest run that ended: `run_id`, `state`, `code` and `harness_code` |
| `harness_code` | the last run's `harness_code`, or null |

`harness_code` is set when a guard of the loop ended the run: `harness_stuck`, `harness_budget` or
`control_unreachable`. Read these as "the run was cut short", not as a research result.

### The "Autonomy & guardrails" card

In Desktop, Remote Web and Mobile, the **Autonomy & guardrails** card is at the top of the agents view. It
sums up what may go on without you and what holds it back. Only the owner or an enrolled person sees it.
All three clients count in the same way and use the same words; they differ only in when they read it.

The card only reads and has no controls. It puts together what the clients could already read, so it
needs no new route and no database migration.

| Part | What it shows |
|---|---|
| **Involvement level** | The project's effective [level](involvement-levels.md) in the words of the inbox: Hands-on, Escalation or Autonomous. If it was lowered, also the level that is set and why. A campaign or an agent can have a level of its own, which is not shown here |
| **Hosted agents** | How many agents the project has, and how many are in each posture below |
| **Open escalations** | New and seen items in the project's [owner inbox](owner-inbox.md) that nobody has settled, and how many are overdue. Snoozed items are left out, as in the inbox count |
| **Active external MCP grants** | How many [grants](mcp-connector-hub.md#grants) are neither revoked nor expired. Expired grants that are still listed are counted apart; they allow nothing. A grant can be used only while its connection is active. An enrolled person sees only the grants they gave |

For grants the card shows counts only, never a secret, token, argument or account label.

The postures come from what each host last reported:

| Posture | Meaning |
|---|---|
| **Running** | The host last reported a run at work. A pause does not stop that run |
| **Paused** | No new run starts |
| **Stopped** | A person or a safety limit stopped the last run. A new one may start |
| **Killed** | The project kill is active or ended the last run. These agents are not counted as paused or stopped |
| **Waiting on an unknown outcome** | A request was sent and may or may not have taken effect |
| **May be waiting on an unknown outcome** | A run may wait for that reason, but the host did not report why. Shown only when there is such an agent |

One agent can count in several postures, so they do not add up to the total. The card also says how many
agents have not reported for more than 3 minutes, or never did.

**"At least"** before a number means that there may be more: the list was longer than the card reads,
part of the inbox could not be read, or a record could not be recognized. The card reads at most 200
agents, 1,000 inbox items and 200 grants.

**When Desktop and Remote Web read it.** The card is read when you open the agents view, when you choose
**Refresh**, and after a pause, resume or stop request is recorded. It does not update by itself in between.
**Refresh** first reads the project list again. Once that worked, it empties the card and reads it
again. If that failed, the card is not read again: it keeps its content, marked as read earlier and
possibly out of date. In the other two cases the earlier content stays while the card is read, and the
card says that it was read earlier.

**When Mobile reads it.** The card is read when you open **Agents**, when you pull the screen down, and at
the app's **Refresh interval**, unless that is **Off**. "Refresh to retry" on the card means: pull the
screen down. While the screen stays open, the card keeps its content and its status line until the new
read has ended. When you come back from another screen, such as an agent you paused, the earlier content
shows at once with a note that it was read earlier, until a new read has ended. A read that is cut short
because the app goes to the background is not a failure and changes nothing: the card stays as it was, even
if some parts had already answered. Only a refusal that had already arrived still clears it. If that was the
first read, the card still says that it is reading.

| What happened | What the card shows |
|---|---|
| Everything was read in full | **Everything on this card was read.** |
| Every part answered, but a number says "at least" | **Every part answered, but some counts may be too low.** |
| One part could not be read | The other parts as usual. The failed part keeps its earlier content, marked as possibly out of date, or says **Not known** if there is none |
| Desktop and Remote Web: **Refresh** failed before it read the card again | The earlier content, with every part marked as possibly out of date. An empty card stays empty |
| Nothing could be read, and there is no earlier content | That autonomy and guardrails could not be read. Refresh to retry |
| The project has no hosted agents, no open escalations and no external MCP grants that you can see | A line that says so, the involvement level, and the grants part with its note that an enrolled person sees only the grants they gave. Other people's grants may still be active |
| The control plane refused any of the reads (HTTP 401, 403 or 404) | The whole card is cleared, including what it showed before, and says that a read was refused |

### The "Memory & context stores" card

In Desktop, Remote Web and Mobile, the **Memory & context stores** card is below the autonomy card. It
counts what the project's agents remember and what was shared with external agents. Only the owner or an
enrolled person sees it. It only reads, has no controls, and uses the same words in all three clients.

| Part | What it shows |
|---|---|
| **Durable memory records** | How many [memory records](agent-memory.md#memory-records) are active, in total and by kind, and the most that a project can hold. How many are archived or expired, superseded or refuted, and pinned by the owner. The time of the latest change to a record, and a note when active memory is near one of its limits. Deleted records and the [notes that each host keeps](agent-memory.md#key-and-value-memory) are not counted |
| **Shared context stores** | How many texts and files a person released to one external agent, by classification (public or project), and when the latest was shared. A file whose release was withdrawn is not listed, so it is not counted |

**What it never shows.** The card shows only counts and times, never the contents of memory or shared
contexts, and no credentials. Titles, texts, files and identifiers are dropped before the card gets
them: on Desktop in the main process, on Remote Web by the web server, and on Mobile in the app as soon as
a reply arrives. The phone reads the control plane directly, so a reply can still carry the text of up to
two records and the shared texts and files. The app does not show or keep them. Because that can be a large
download, the app reads this card only when **Agents** opens and when you pull the screen down, not at
the **Refresh interval**. The card says so.

On Remote Web the web server also leaves out the size of active memory in bytes, how full it is and the
limits by kind. It passes on only the record counts, the most records that a project can hold, and whether
active memory is near a limit.

**When there is more.** The card reads at most 5 pages of 40 shared contexts. If it did not reach the end of
the list, the counts say "at least", a note says that there may be more, and no latest time is given, because
the newest contexts come last.

The control plane says with each page whether the list goes on, so withdrawn files cannot make the list look
shorter than it is. A control plane from before this card does not say that. With one, the card always says
"at least" and **Every part answered, but some of it may be incomplete.** Update the control plane to get exact counts.

On Desktop and Remote Web the card is read at the same times as the autonomy card, except that a pause, resume
or stop request does not read it again. On Mobile a part that could not be read waits for the next time you
open **Agents** or pull the screen down; the app reads the card again by itself only after a lost connection
returns, or if the app went to the background during the first read. A failed, cancelled or refused read has the same effect as there: a part that timed out (HTTP 408) or failed keeps its last counts, marked as possibly out of
date, and a refusal (HTTP 401, 403 or 404) of any of its reads clears the whole card. Each card is read and
cleared on its own. If every part answered but something is incomplete, for example because records changed
while they were read, the card says **Every part answered, but some of it may be incomplete.** An empty
project shows only a line that says so.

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
- **Durable memory records.** [Agent memory, context and tools](agent-memory.md) describes these
  records, context search, the brief, handoffs and context recovery in full. The control plane also keeps typed memory records for a project, under
  `/projects/{id}/memory-records`. A credential with `loop:pause` can list, write, change and archive
  them; only the owner can use `owner-edit` (which also pins) or `DELETE`, and only the owner can change a
  record that is pinned or that the owner archived. A change names the
  `expected_revision` it read, and a stale one is refused with `memory_revision_conflict`. A `lesson`,
  `anti_pattern` or `decision` without `evidence_refs` is kept as a `hypothesis`. A project keeps at
  most 2,000 active records and 4 MiB of their text; past that a write is refused with
  `memory_quota_exceeded` until something is archived. Each kind also has a cap; at the cap for
  `run_summary` or `handoff`, a new one archives its author's oldest unpinned one. Records are data and grant nothing. An owner's
  delete clears the record's text, but not a copy the host mirrored earlier or one in an older backup.
  An agent uses them with `memory_search`, `memory_read`, `memory_write` and `memory_archive`;
  `read_memory` and `write_memory` still use the host's own store. Memory mirrored before the
  upgrade to schema 105 is copied into records once.
- **Start-up brief.** A hosted run opens with a brief of at most 24 KiB read from the control plane:
  owner messages, the last handoff and run summary, open campaigns and proposals, open questions,
  limits, pinned memory and search hits for the campaigns that woke it. It comes beside the host's
  own memory and notes. Its digest is in the run log. If it cannot be read, the run starts without
  it, and both the agent and the log are told so.
- **Run summary and handoff.** When a run ends, the loop writes a `run_summary` from the run log
  without a model call: outcome, commits, open campaigns, notes and stop reason. If the agent wrote
  a handoff, in the reserved last step or under `Learned:`, `Next:` and `Avoid:` headings in its
  final message or a note, that becomes a `handoff` record. Both are cut to fit the brief; the run
  log keeps the whole text. A write that fails (an unreachable control plane, a full quota) is
  logged and never changes the run's outcome; the host does not send it again by itself. A subtask
  gets no brief, and its summary stays in the log.
- **A full context.** At 65% of the input limit the agent is asked, once per run, to save its
  findings; from about 70% to 75% older turns are shortened. The limit is
  `max_input_tokens_per_call`, or the input that `max_cost_cents_per_call` can pay for beside a full
  answer when that is less. With a limit of 40,000 the agent is asked at about 26,000 tokens. The size
  is the provider's own count once a call of the run was counted, and new content since then is
  estimated on the high side, so a large new result can bring the request a little early. Before the
  first count, for example after a restart of the host, the whole size is such an estimate. If a request still does not fit, old tool results
  become digests, then only the goal, the brief, the latest handoff, recent turns and the owner's
  answers are sent. The run log keeps every tool output whole. If nothing fits, the run ends `failed`
  with the code `context_exhausted`, the loop writes a handoff from the log, and the wake returns to
  the queue for one continuation run, also when the run had waited for the owner or a campaign. If
  the continuation is exhausted as well, or none can be queued, no further run is started and a
  request to the owner appears in the [inbox](owner-inbox.md). A wake that the exhausted
  continuation still held counts as undelivered.
- **Prompt caching.** A run that opens with a brief is sent with cache markers on its tools, system
  text and opening message. Cost limits count what those markers cover at the cache write price.
- **Context search.** `GET /projects/{id}/context-search?q=...` searches what the project already
  holds: memory records, campaign outcomes, experiment designs, mirrored notes, output metadata and
  delegated trading data decisions. Every word of `q` must match; `source_kind`, `kind`, `status`,
  `tag`, `subject`, `agent`, `since` and `until` narrow the result, and without `q` the newest
  documents are listed. It needs `loop:pause`. An agent also needs `campaign:read`, `results:read`
  and `artifact:read` to find campaigns (its own only), experiments and outputs; a source it may not
  read is named in `withheld`, not refused. It finds only the notes and data decisions it recorded
  itself. Measured or sealed results, file contents, prices, vendor rows and tool output are never
  indexed. An experiment's metric appears by name, without its value. Text that someone typed into a
  memory record, note, campaign or experiment is indexed as it was written.
  The control plane copies changes into the index about once a minute; newer rows are found directly
  (`search_mode` is then `fts5+like_tail`). An agent searches with `context_search`. The full-text file `context-index.sqlite3` in the state
  directory can be deleted at any time, and is not part of a backup. The owner can index a project
  again with `rebuild=true`; an agent's `rebuild` is ignored.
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
- plan experiments, read the attempt ledger and research-data metadata, record research notes and ask
  for authority, with the tools listed in
  [tool access and refusals](agent-tools/tool-access-and-refusals.md);
- expand a wave as a **dry run** (`tessera_expand_campaign_wave`), when the profile lists it;
- ask you a question and wait (`ask_owner`), put a structured question in your
  [inbox](owner-inbox.md) and go on (`request_decision`), and start one level of subtasks;
- ask what it may do, and why not (`describe_capabilities`).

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
- `stop` ends the open runs, including one that is only just starting: it then ends before its first
  model call. A stopped run is not retried. A wake that no run has taken yet still gets its run; use
  `pause` to hold those too. Running campaigns are not cancelled. A model or tool call that is under
  way is finished first.
- `systemctl kill -s HUP --kill-whom=main tessera-agents` makes the host read the profiles, policies
  and module manifests again. An agent changes over once its current run ends or parks.
- The project kill flag, or the file `/var/lib/tessera-agents/agent-loop.kill`, stops every agent.

`tessera-health-check-agents.timer` is an optional probe that fails when the service is down. It does
not find one that hangs: see [service health and alerts](operations/health-and-alerts.md).

## When the service refuses to start

It prints `tessera-agents: start refused (<code>)` and exits 78, and the unit does not restart. This
happens when something all agents share is unusable, or when no agent is configured. After a start
that was not refused, its process is named `agents-ready`, which
[`tessera deploy-upgrade`](deploy-upgrade.md) waits for:

| Code | Fix |
|---|---|
| `owner_credential_refused` | the credential belongs to the owner or a person; see [below](#owner_credential_refused) |
| `no_agents_configured` | add a profile **and** a policy file for the same agent name |
| `api_key_environment_present` | remove the API key from the service's environment variables |
| `platform_manifest_owner_untrusted`, `platform_manifest_directory_owner_untrusted` | root must own `platform-agent-manifest.json` and its directory: `chown root` the one named |
| `platform_manifest_writable_by_others`, `platform_manifest_directory_writable_by_others` | group or others can write it: `chmod go-w` |
| `platform_manifest_unreadable`, `platform_manifest_not_a_regular_file` | the file is missing, cannot be read by the service, or is a link |
| `refused` | the cause has no short code: check that `platform-agent-manifest.json` is valid JSON |

The same endings after `agent_profile_`, `policy_file_` and `module_manifest_` name a problem with one
agent's own files. That agent is then refused and the others run. The code never contains a path.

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
| `module_manifest_unknown` | the profile names a module manifest that is not in the directory |
| other `module_manifest_` and `manifest_` codes | the module manifest is malformed, or holds something a hosted agent may not get; copy it again from the release |
| `run_budget_below_two_calls` | a live profile's `budget_cents_per_run` is below twice its `max_cost_cents_per_call`; raise the first or lower the second |
| `refused` | the cause has no short code: check file ownership and mode, and that the profile and policy are valid |

See [an agent that is refused](agent-reliability.md#an-agent-that-is-refused).

## Evidence limits

The loop, host, caps and wakes are covered by tests with scripted or fake models and an in-process
control plane ([agent loop evals](agent-loop-evals.md)). These tests do not show that a live model
does useful research, or that the units work on your host. A hosted agent's reply is a claim; use
campaign receipts and [research records](research-human-records.md) as evidence.
