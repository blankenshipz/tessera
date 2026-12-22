# 0256 — Live agents: always-on supervisor, owner talk surface, proposal log and per-agent caps

## Status

Accepted. Builds on [ADR 0201](0201-agent-tool-registry.md) (the agent tool registry and its
permission tiers), [ADR 0203](0203-agent-loop-runtime.md) (the agent loop, its append-only run
log, owner questions and kill switches) and [ADR 0254](0254-configurable-route-limits.md)
(layered concurrency limits). The one-shot `tessera-reasoning.service` path is unchanged.
Amended by [ADR 0353](0353-delegated-approver-service.md): a separate service, not this
supervisor, asks for delegated approvals.

## Context

ADR 0203's loop runs one goal to an end state and stops. A research agent that works for an
owner over days needs more than that: something must wake it when the owner writes or a
campaign ends, the owner must be able to read what it did and steer it without opening a
database, and its spending must stay inside caps the agent cannot change. The platform's
own checks (grant, project budget, paid-route admission, the model-spend ledger, delegation and
self-approval) already bound every principal. What was missing was a per-agent policy narrower
than those, a record of each experiment the agent proposed, and a host that keeps the agent
alive without ever rerunning a run that has ended.

## Decision

1. **One always-on supervisor hosts the named agents.** `tessera_agent.agent_supervisor`
   (`tessera-agents.service`) hosts every agent in an operator directory: per agent a profile
   (`<agent>.json`: standing goal, tool allowlist, run limits, schedule, model) and an
   owner-only policy (`<agent>.policy.json`). Each run is an ordinary ADR 0203 loop run.
   - **A wake starts a new run identity** (`<agent>.<UTC stamp>.w<n>`), minted once in the
     host's book and checked unused before it starts. Wakes are: an owner message; an owner
     answer whose run has already closed; a campaign of the agent's proposal log being approved,
     blocked, or ending (finished, failed, stopped or cancelled), once per transition, with its
     status, stop reason and stage counts; a schedule tick (default every 6 hours since the last
     wake; a profile sets `schedule_hours` or `schedule_minutes`, not both).
   - **A run may wait for its own campaign.** `wait_for_campaign` parks the run
     `waiting_campaign`; the same run resumes when the campaign reaches a watched status or the
     wait's deadline passes. The deadline is at most an hour and is cut to the run time left,
     and the wait counts as run time. A pending wake only about campaigns that parked runs
     await is held; it is dropped once a resumed run's model has seen the campaign's status,
     and otherwise starts a run. The tool is the hosted loop's own: it is offered without a
     profile entry to a root run whose allowlist holds `tessera_get_campaign`, reads through
     that tool under the agent's policy, refuses another principal's campaign
     (`not_own_campaign`), and is pinned in the run spec, not in the tool catalog.
   - **A `waiting_owner` run resumes.** An answer to an open run's question is observed by that
     run, as are its stop, kill or expiry. A run that crashed resumes from its log.
   - **A closed run is never rerun.** The supervisor only drives a run that is not terminal; a
     terminal run is never started or driven again.
   - **Wakes merge.** A wake that arrives while a run is running, or while the agent is paused
     or killed, joins one pending wake, which starts when the agent may run again.
   - **A quiet host.** A report is sent when the status, the log or a proposal changed, and
     otherwise once a minute; its idempotency key carries an increasing sequence. After repeated
     failures to read the inbox, or to report, that agent's retries back off from the poll
     interval to at most 60 s until one succeeds.
   - **Harness trips are not science.** The status (`last_run_outcome`), the log and the host's
     output add a `harness_code` to a run the harness ended: `harness_stuck`, `harness_budget`
     (steps, money or time) or `control_unreachable`. The run's own state and code are unchanged.
   - **Controls.** The global kill (the local marker file or the project kill flag), the
     ordinary per-run stop and the per-agent pause flag are honoured: while killed or paused
     nothing starts and nothing resumes. Open runs are driven once so each logs how it ended,
     with no model call.
   - **The caps are always wrapped.** Every hosted run's executor and spend ledger are the
     policy-wrapped ones (`PolicyToolExecutor`, `AgentSpendLedger`); there is no unwrapped
     path. A profile may not list `tessera_delegated_approve_campaign`.
   - **Start-up fails closed.** The service refuses API-key environment variables before it
     reads anything, reads the agent token and the model key only from
     `$CREDENTIALS_DIRECTORY`, refuses an owner or person credential, and checks its manifest
     copy against the control plane's toolset digest. It calls the model live only for a
     profile with `live_model` set, after the recorded admission and model-tier checks; any
     other profile's model steps are refused `provider_not_enabled`.

2. **The owner talks to an agent through owner-only routes.** `tessera_control.agent_talk`
   adds routes under `/projects/{id}/agents` (list, status, messages, pause, resume, stop,
   log), `/projects/{id}/agent-experiment-proposals` and `/projects/{id}/agent-questions`.
   - They are `owner` in the route-access table: an agent, worker or loop credential is
     refused `owner_route_denied` before the handler, and the store requires a person again.
   - **A message is data, never a grant.** `agent.owner_message` is recorded as input for the
     agent. It never grants, approves or changes a permission, a cap or a toolset, and the
     supervisor frames it to the model the same way.
   - **Stop** records `agent.stop_requested` and also writes the ordinary per-run stop
     (`agent_run.stop_requested`) for each open run the host last reported.
   - **The host's two routes.** The supervisor (an agent credential with the agent-loop
     control scope) posts `agent.reported` (status, new log lines, changed proposals) and reads
     its inbox (owner messages, controls, the pause flag, the project kill flag, and owner
     answers only for runs this host reported for the agent or asked the question in, filtered
     on the server). A report is what the host says; the run log on the host is the record.
   - **Who holds an agent's name.** The owner binds a name to one active agent principal of the
     organization with `POST /projects/{id}/agents/{agent}/host` (`agent.host_bound`; `tessera
     agent host AGENT --principal-id ID`), which also reassigns it, for example after the
     host's token is rotated to a new principal; `--release` (`host_principal_id` null) frees
     it. A bound name is reported for, and its inbox read, by the bound principal only; any
     other principal is refused. An unbound name is held by the first principal to report it
     since the last release, so an operator who wants no other agent credential of the project
     to be able to claim a name binds it before the supervisor first reports. The binding is an
     owner act only; an agent credential is refused `owner_route_denied`.
   - Everything is an event in the `events` table, written with its idempotency record in one
     transaction.
   - **The CLI and MCP are thin clients.** `tessera agent list|status|say|answer|questions|log
     [--follow]|proposals|proposal show|approve|pause|resume|stop|host`, and the same routes
     (except the host binding, CLI and HTTP only) as MCP tools (`tessera_agents`,
     `tessera_agent_status`, `tessera_agent_say`, ...) on a separate server started with
     `--agent-talk-tools` and a person's own credential.
   - **Approve is the ordinary approval.** `tessera agent approve PROPOSAL_ID
     --expected-spec-digest D` calls `POST /campaigns/{id}/approve` for the proposal's
     campaign with the spec digest the owner reviewed, and nothing else.

3. **Every proposed experiment is in an append-only proposal log.**
   `tessera_agent.agent_proposals` records each campaign the agent previews through
   `tessera_submit_campaign`. Identity is (agent, run, request digest); each state reached is
   a new row, and the reasoning store's triggers refuse updates and deletes. States:
   `proposed`, `submitted`, `refused`, `approved`, `running`, `finished`, `failed`,
   `withdrawn`. A record holds the hypothesis (the campaign's name), the stages it tests, the
   request and spec digests, the estimated cost (the campaign's cap) and GPU hours (an upper
   bound), the data scopes, and the campaign id and receipts once submitted. The supervisor
   follows each live proposal's campaign. Export is one plain-text line per proposal, as
   markdown or JSONL. A request already submitted in a run passes the policy again only as a
   commit re-sent under the idempotency key it was submitted with (a crash re-send, which the
   server replays); any other preview or commit of the same request in the same run is refused
   `agent_proposal_submitted` before the control plane and leaves the log unchanged, so a
   second campaign cannot skip the caps or the log.

4. **A per-agent policy caps spend and concurrency at the tool boundary.**
   `tessera_agent.agent_policy` loads the policy file and refuses one that is a symlink,
   writable by group or others, or not owned by a trusted uid. The caps only narrow; the
   platform's checks run after them, unchanged. The template's caps:
   - model spend 300 cents per UTC day (`agent_cap_model_day`), inside the profile's own
     model-spend ledger cap of 500 cents per day;
   - compute (a campaign's budget cap) 100 cents per campaign (`agent_cap_campaign`), 300
     per UTC day (`agent_cap_compute_day`), 1000 per ISO week (`agent_cap_compute_week`). A
     campaign counts from `submitted` on, including after it is stopped or cancelled
     (`withdrawn`): stopping never gives its cap back;
   - one live campaign (`max_live_campaigns`, `agent_cap_concurrency`) and a campaign width of
     one stage (`max_concurrent_stages`).

   Other refusals: `sealed_partition` (a holdout or scorer tool, a spec declaring a holdout,
   or an argument naming a sealed scope the policy lists, at preview and at commit);
   `self_approval` (the agent's own campaign); `outside_delegation`; and
   `agent_policy_unavailable` when the policy state cannot be read (fail closed).

5. **Concurrency goes through the ADR 0254 layers.**
   - **Live campaigns** are bounded by the lowest of the policy's `max_live_campaigns` and the
     project's human-set `max_concurrency` layer, read with the run's credential.
   - **Campaign width.** Once a campaign runs, the agent writes min(policy width, binding
     project/operator/route layer) as an agent-set campaign layer. The clamp is recorded on the
     proposal. The per-agent width is applied after the campaign starts, not at submission, so
     it is not a hard cap: until the supervisor's next tick writes it (about 15 s, longer if the
     write fails), the campaign runs under the project, operator and route layers only and may
     start more stages than `max_concurrent_stages`. It never exceeds those human-set layers.
   - **Lower only.** The agent may lower (or keep) a campaign's limit at any time. It never
     raises one; a person raises limits (ADR 0281, refusal `agent_cap_concurrency`). The host
     checks this first; the server checks it again in `campaign_steering.py` (403 or 422). No
     agent call touches the project, operator or route layers.

6. **Deployment.** Templates are `deploy/remote-agent-platform/agents/chem-researcher.json`
   (24 steps, 1800 s per run) and `chem-researcher.policy.json` (the caps above, no
   delegation). `tessera-agents.service` has an `[Install]` section; enable it only in a drain
   window. Installing the file starts nothing.

## Consequences

- **The caps are enforced at the agent host's tool boundary, not server-side per agent.** The
  platform's caps still hold underneath. A host built without `PolicyToolExecutor` and
  `AgentSpendLedger` has only the platform's caps; the supervisor always wraps.
- **Delegated auto-approve needs an owner-created delegation.** The policy can name one, and
  the proposal then records the `delegation` route for a campaign within
  `auto_approve.max_campaign_cents`. The agent itself never approves: its own campaign is
  refused `self_approval`, and the approve tool cannot be in its profile. Without a delegation
  every campaign waits for the owner. This supervisor does not run a separate delegated
  approver; `tessera-approver.service` is one (ADR 0353).
- **No control-plane schema migration.** The talk surface is events in the existing `events`
  table; the schema version is unchanged. The proposal log, the agent's model spend and the
  supervisor's wakes, cursors and report marks are tables in the agent host's private
  reasoning store, created on demand.
- Until the supervisor syncs a proposal, a finished campaign still counts as live (fail
  closed).
- A report shows what the host says it did. Campaigns, approvals and receipts stay in their
  own tables and remain the evidence.
