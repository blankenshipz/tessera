# Off-platform agents working with hosted agents

This page is the contract between an agent whose model runs outside Tessera (Claude Code, Grok
Bot, any MCP or A2A client) and an agent the platform hosts
([ADR 0256](decisions/0256-live-agents-supervisor-talk-surface.md)). It says which credential
does what, how to steer, how to wait, who approves, what results mean and when to retry.

Rules marked **enforced** are refused by the platform, or by the `tessera-mcp` command where the
text says so. Rules marked **client rule** are not: nothing in Tessera sees the violation, so the
client or the operator must keep them.

| Term | Meaning |
| --- | --- |
| Off-platform agent | An external client. Its model runs outside Tessera. |
| Hosted agent | A named agent run by `tessera_agent.agent_supervisor`. |
| Owner seat | A **person's** `human_session` credential held by a `tessera-mcp --agent-talk-tools` process. Talk only. |
| Peer seat | The off-platform agent's own enrolled **agent** credential. |
| Approver seat | A separate agent credential holding `campaign:decide_delegated`. |
| A2A seat | A peer bearer whose SHA-256 the peer's operator mapped to `{tenant, agent_id, project_id}`. |

## What this is and is not

1. **An agent credential cannot steer a hosted agent.** Every talk route is an owner route; an
   agent, worker or external-scope credential is refused `403 owner_route_denied` before the
   handler. An off-platform agent steers only through the owner seat, and the record then names
   the person.
2. **A2A does not reach the hosted supervisor.** It is a discovery and reference-exchange
   channel. No A2A task enters an agent's inbox.
3. **Nothing is pushed.** There is no webhook, callback URL, server-sent event, MCP server
   notification, A2A push or long-poll route. Waiting means reading at a bounded cadence; for a
   hosted agent's status, `tessera_agent_wait` does that inside one call.
4. **An agent credential reads only campaigns it submitted.** A peer seat cannot read a hosted
   agent's campaign, receipt or outputs. Such results arrive as host-reported data on the owner
   seat, or from a person.
5. **An off-platform approver cannot approve a hosted agent's campaign**, even inside a signed
   delegation: control answers HTTP 409 `self_approval_undeterminable`. The
   [delegated-approver service](delegated-approver.md) is the intended path
   ([below](#an-off-platform-agent-as-approver)).

## Seats and credentials

| Seat | Server start | Tools |
| --- | --- | --- |
| Peer | `tessera-mcp` | The always-on set (status, contexts, proposals, workflow, generated outputs, results), plus the campaign set and others by enrolled scope. |
| Owner | `tessera-mcp --agent-talk-tools` | The always-on set plus `tessera_agents`, `tessera_agent_status`, `_wait`, `_say`, `_answer`, `_log`, `_memory`, `_proposals`, `_proposal`, `_questions`, `_pause`, `_resume`, `_stop`. |
| Approver | `tessera-mcp` with `campaign:read` and `campaign:decide_delegated` | `tessera_list_approval_delegations`, `tessera_get_approval_delegation`, `tessera_delegation_escalations`, `tessera_unattended_authority`, `tessera_delegation_pending_campaigns`, `tessera_delegated_approve_campaign`, `tessera_delegated_gate_decision`. Not for hosted agents' campaigns. |

An off-platform agent is never given a server started with `--approval-tool`,
`--person-enrollment-tool`, `--reasoning-grant-tool`, `--model-spend-resolve-tool`,
`--review-decision-tool`, `--licence-policy-revoke-tool` or `--provider-registration-tools`.

What the platform enforces:

| Boundary | Rule |
| --- | --- |
| Owner routes | Only the root owner or a `human_session` that is neither an external-agent nor a smoke-approver credential ([ADR 0202](decisions/0202-owner-access-from-principal.md)). Headers never change this. |
| Agent scopes | An agent call needs the enrolled action and a matching `X-Agent-Destination`. |
| Campaign reads | An agent reads only campaigns it submitted, or whose approved submission it consumed. Any other id answers 404. |
| Agent name | Reports and inbox belong to the principal the owner bound. An unbound name is held by the first principal to report it. |
| Self-approval | A delegated approval never comes from the submitting principal or its run tree ([ADR 0122](decisions/0122-owner-signed-approval-delegations.md)). |
| MCP adapter | Allowlisted calls only. A denial body is never relayed. |
| Talk-only owner seat (S1) | `tessera-mcp` refuses to start with `--agent-talk-tools` and any other tool option, including `--campaign-tools` and `--approval-tool`. The command enforces this, not the control API. |

Seat rules. S1 is **enforced** by the `tessera-mcp` command; S2 to S4 are **client rules**:

- **S1. The owner seat is talk-only.** Start it with `--agent-talk-tools` and no other tool
  option. With campaign or approval tools as well, the client could submit as the person and then
  approve as a person, which the self-approval rule does not refuse. `main()` therefore exits with
  status 2 before it reads the credential or contacts control:

  ```text
  --agent-talk-tools cannot be combined with --campaign-tools: the owner seat is talk-only (rule S1). Run a separate server for the other tools
  ```

  The message names every option that was mixed in. Options that turn a group off, such as
  `--no-campaign-tools`, are allowed. The check covers one process: it cannot see a second server
  started with the same person's credential, so never give the off-platform agent one.
- **S2. The off-platform agent's sandbox cannot read the owner-seat token file.** The adapter
  process holds it. An agent that can read the file holds the person's full authority, including
  campaign approval. Only your deployment guarantees this; Tessera cannot.
- **S3. A peer seat is not enrolled with `loop:pause`.** That is also the agent-host scope: its
  holder can claim any unbound agent name. Bind every hosted agent's name before exposing a
  project to off-platform agents:

  ```sh
  tessera agent host AGENT --principal-id PRINCIPAL_ID
  ```

- **S4. One principal per role.** Proposer, approver and agent host are three principals. A peer
  seat never holds `campaign:decide_delegated`.

Enroll a peer seat as in [the MCP workflow](mcp-full-workflow.md). The configuration holds
references only: `TESSERA_CONTROL_URL`, `TESSERA_AGENT_TOKEN_FILE` (an owner-only regular file,
reopened on every call), `TESSERA_PROJECT_ID`, `TESSERA_AGENT_DESTINATION` and optionally
`TESSERA_CONTROL_CA_FILE`.

## Discovery

**MCP.** The server runs over stdio, protocol `2025-11-25`, and names itself
`Tessera research bench`. Capabilities are exactly `tools/list`: a tool is registered only when
its scope is enrolled, and an unreadable scope set registers no optional tool
([tool registry](decisions/0201-agent-tool-registry.md)). Check for the tools you need by name;
never rely on a count. `tessera_status` returns the caller's identity, `actions`, `destination`
and `expires_at`. It answers only for an enrolled agent credential, so on the owner seat it is
refused with HTTP 403; probe that seat with `tessera_agents`. `POST /agent-tools/toolset`
describes the tools a *hosted* run can call, not your own.

**A2A.** `GET /.well-known/agent-card.json` needs no credential. The card's `name` is the
recipient's agent id, its one interface is JSON-RPC protocol 1.0, streaming and push are off, and
its skills are `reference-exchange` and `registered-public-output`. It states that no model runs
and nothing is verified, and it advertises no hosted-agent skill because none exists.
`SendMessage`, `GetTask` and `CancelTask` work; every other method returns an error. Setup, the
closed envelope and the authority check are in [A2A peer](a2a-peer.md).

## Steering a hosted agent

| Intent | Seat | Call | Record |
| --- | --- | --- | --- |
| Give a goal or steer | Owner | `tessera_agent_say(agent, text, idempotency_key)` | `agent.owner_message`; the answer carries `message_id` and `cursor` |
| Answer its question | Owner | `tessera_agent_answer(run_id, question_id, answer, idempotency_key)` | `agent_run.owner_answer` |
| Hold, release, stop | Owner | `tessera_agent_pause`, `_resume`, `_stop(agent, reason, idempotency_key)` | `agent.paused`, `agent.resumed`, `agent.stop_requested` |
| Hand over a document | A person, then A2A | The person discloses a curated context to the hosted credential; A2A `SendMessage` carries its id | A context record; a peer task |
| Wait for it | Owner | `tessera_agent_wait(agent, cursor, timeout_seconds)` | None; it only reads |
| Do its own work beside the agent | Peer | `tessera_submit_campaign` and the rest, under its own scopes | Its own records and principal |

### A message is data

The hosted model receives a message as untrusted data under its standing goal. It cannot approve,
raise a cap, change the toolset or open a sealed scope (**enforced**, whatever the text says).

The event is `agent.owner_message` whoever typed it, and it names the **person's** principal. An
off-platform agent therefore puts a provenance line first in every message and answer
(**client rule**):

```text
[via off-platform agent: <client name>/<model>; session <id>]
```

The line is caller-attested and unverified, like every other external-agent provenance field.

### Budgets and scope

An off-platform agent cannot set a hosted agent's budget, tools or project. The operator's
profile (`<agent>.json`) and policy (`<agent>.policy.json`) fix them, over the platform's own
grants, project limits and spend ledger. It can read them (`status.caps`, `model_cents_today`,
`compute_cents_today` in `tessera_agent_status`) and may ask for less in its message. A request
for more is a request to the person. For its own campaigns it sets `budget_cap_cents` and may
only lower it later (`tessera_reduce_campaign_budget`).

### One writer per run

1. **One run at a time.** A message that arrives while a run is running, or while the agent is
   paused or killed, joins one pending wake. It does not interrupt. To interrupt, use
   `tessera_agent_stop`.
2. **Do not stack messages** (client rule). After a `say`, send nothing more until
   `status.inbox_cursor` has reached the message's `cursor` and `state` is not `running`. Stacked
   messages merge into one run, and you cannot tell which one a reply answers.
3. **A question belongs to its run.** Only `tessera_agent_answer` resumes a `waiting_owner` run.
   A `say` starts a second, competing run.
4. **Do not act on the hosted agent's campaigns.** The platform answers 404. Do not fix that with
   a wider credential: tell the agent, or tell the person.
5. **One off-platform controller per hosted agent** (client rule). Two controllers on one owner
   seat are indistinguishable on the platform.
6. **Stop in this order:** `tessera_agent_pause`, then `tessera_agent_stop`, then the person's
   project kill (`POST /projects/{id}/agent-loop/kill`), which is on no agent seat. Each is a
   recorded request, not proof that the host saw it. The proof is the next report: a log line
   `state stopped`, or `paused: true` with no `current_run`.

### A2A references

`reference` is an opaque string. These forms fit the peer's pattern:

| Reference | Names |
| --- | --- |
| `<agent context id>` | A curated context |
| `tessera:campaign/<campaign id>` | A campaign |
| `tessera:proposal/<proposal id>` | A hosted agent's proposal |
| `tessera:agent-run/<run id>` | A hosted run |
| `tessera:receipt/<sha256>` | A stored receipt digest |

A reference grants nothing and proves nothing. A result reference is stored `verified: false`,
and the receiver resolves it under its own credential or is refused.

## Waiting without polling

### What you can observe

`tessera_agent_status(agent)` returns `state`, `reported_at`, `current_run`, `paused`, `killed`,
`last_reply`, `messages_not_yet_read`, `open_proposals`, `waiting_questions`, `actions`,
`watchdog` and the host's raw `status`. `tessera_agent_wait` returns the same answer under its
own `status` field.

| `state` | Meaning | What to do |
| --- | --- | --- |
| *(null)* | The host has never reported. | Messages queue. Tell the person if it lasts. |
| `starting` | A host's first report. | Wait. |
| `idle` | No open run. | Read `last_reply`; send the next message if any. |
| `running` | A run is driving. | Wait; do not send. |
| `waiting_owner` | A run asked a question. | `tessera_agent_questions`, then answer, or pass it to the person. |
| `waiting_campaign` | A run is parked on its own campaign ([version notes](#version-notes)). | Wait until its `deadline_at`. |
| `paused`, `killed` | A control holds the agent. | Nothing starts. Tell the person. |
| `control_unreachable` | The host could not read its inbox. | Back off. |
| any, with an old `reported_at` | The host may be down. | See [named cases](#named-cases). |

**Done is not a state.** A unit of delegated work is done when `inbox_cursor` has reached the
message's cursor, `state` is `idle`, **and** the log of the run that took the message ends
`state completed`. Only then is `last_reply` its answer.

A campaign's `status` is `submitted`, `running`, `blocked`, `succeeded`, `failed`, `stopped` or
`cancelled`, with the transitional `paused_delegation_lapsed`, `stopping` and `cancel_requested`.
A hosted agent's proposal is `proposed`, `submitted`, `refused`, `approved`, `running`,
`finished`, `failed` or `withdrawn`. An A2A task is `TASK_STATE_INPUT_REQUIRED`,
`TASK_STATE_WORKING`, `TASK_STATE_COMPLETED` or `TASK_STATE_CANCELED`.

### Cursors

`tessera_agent_log(agent, after, run_id)` takes `after` and returns `next_after`, at most 200
reports a call. The project lab book and notebook reads have their own cursors.

- **C1.** Persist `next_after` with your idempotency keys and resume from it.
- **C2.** A cursor never goes back. Reading at or past the head returns no entries and the
  `after` you sent. That is not an error, so never invent a cursor.
- **C3.** A cursor belongs to one control database. After a restore, trust none of them
  ([below](#after-a-restore)).
- **C4.** De-duplicate log entries on `(run_id, seq)`. One report holds many entries with one
  cursor.

`tessera_agent_memory(kind, agent, key, after, limit)` reads what the hosts mirrored of their
agents' memory (the latest value of each key per agent) or, with `kind="notes"`, their notes.
Its `after` and `next_after` follow C1 to C3; read on while `more` is true. The host's own store
is the record, and a write appears here with the host's next accepted report.

The cursor of `tessera_agent_wait` is a different thing: an opaque `status-…` digest of the last
status, with no order. Pass it only to that tool. C2 to C4 do not apply to it.

### The bounded wait

`tessera_agent_wait(agent, cursor=None, timeout_seconds=45)` is on the owner seat. It returns when
the agent's status changes or the time runs out, whichever is first.

| | |
| --- | --- |
| `agent` | The hosted agent's name. |
| `cursor` | The `cursor` of an earlier wait. A change since then returns at once, so none is missed between calls. Without it, the wait is for a change from the status at the start of the call. |
| `timeout_seconds` | An integer from 0 to 300, default 45. 0 is one read. |
| Returns | `agent`, `changed`, `cursor`, `waited_seconds`, `polls`, `status`. |

- The server process reads the status route every 5 seconds. It writes nothing and sends the agent
  nothing. A last read that hangs is dropped after 5 seconds. A first read that hangs ends the
  wait with an error after `timeout_seconds`, or after 5 seconds if that is longer.
- A change is any difference in the status except `reported_at`, which moves on every heartbeat.
- **`changed: false` means only that the time passed.** It does not mean that the agent is done or
  down. Read `status.reported_at` for a sign of life.
- **`changed: true` does not mean done.** Your own message can be the change, because it raises
  `messages_not_yet_read`. Apply the "done" test above.
- A `timeout_seconds` out of range or an invented cursor is refused before any request. A failed
  read ends the wait with its error; wait again with the same cursor if the error was not a refusal.
- If your client's own tool timeout is shorter than the wait, ask for less.

To send and wait without missing the answer:

1. Call `tessera_agent_wait` with `timeout_seconds=0` and keep its `cursor`.
2. Send with `tessera_agent_say`.
3. Call `tessera_agent_wait` with the kept cursor. Repeat with each returned cursor until the work
   is done or your deadline (W4) passes.

### Cadence

The supervisor polls every 15 seconds by default, so faster reads mostly return the same bytes.
Reads write nothing.

- **W1. One cheap probe.** For a hosted agent, repeat only `tessera_agent_wait`, never
  `tessera_agent_status` in a loop. Read the log, proposals or questions after a change.
- **W2. Floor and backoff.** This is for what the wait tool does not cover: A2A tasks, a peer
  seat's own campaigns, and servers without the tool. Never probe more often than every 15 seconds.
  With no change, double the interval up to 300 seconds. Reset after you send something.
- **W3. Use the platform's wake.** Leave "report when campaign X ends" with the hosted agent. The
  supervisor wakes it when its campaign finishes or fails.
- **W4. Bound every wait.** Choose a deadline first. At the deadline report "no answer by T"; do
  not send a second message.
- **W5. A2A has no subscription.** Keep the task id and call `GetTask` on the same schedule.
  Tasks cannot be listed, so a lost id is lost.
- **W6. Withdrawn for hosted agents.** It told the client harness to sleep between status probes,
  so that no model turn was spent on each. `tessera_agent_wait` now does the sleeping: one call
  covers up to 300 seconds. Keep the old rule only for the probes that W2 covers.

W1 to W5 are client rules. The bounds of the wait are enforced by the tool.

## Approvals and escalation

> **An off-platform agent never approves beyond bounds a person signed, and never approves its
> own work.**

| Check | Kind |
| --- | --- |
| `POST /campaigns/{id}/approve` refuses every agent credential. | Enforced |
| Only a person creates or revokes a delegation. Its terms are immutable and it expires within 30 days. | Enforced |
| A delegated approval is evaluated from the written terms at request time. Outside them: 409 `outside_delegation`, nothing changes, and one escalation is recorded for the owner. | Enforced |
| The proposer is not the approver: 409 `self_approval`, or `self_approval_undeterminable` when the platform cannot tell. | Enforced |
| An off-platform approver does not approve a hosted agent's campaign: 409 `self_approval_undeterminable`. | Enforced |
| S1: no talk tools together with campaign or approval tools in one server. | Enforced by the `tessera-mcp` command |
| S4: one principal per role. | Client rule |

### What a gate looks like

| Gate | On the owner seat | On the peer seat (own work) |
| --- | --- | --- |
| Awaits approval | Proposal `submitted` with `approval.route` `owner` or `delegation` | Campaign `submitted` |
| Policy cap | Log `refusal` with an `agent_cap_*` code; proposal `refused` | Not applicable |
| Sealed scope | Refusal `sealed_partition` | HTTP 409 |
| Outside the delegation | `outside_delegation`, for the approver that asked | `tessera_delegation_escalations`, for its own campaigns |
| The agent asks | `waiting_owner` and `tessera_agent_questions` | Not applicable |
| Blocked | The proposal stays as it was | Campaign `blocked`; `tessera_campaign_stage_status` |

### Handing over to the person

1. **Classify.** A cap, a scope the policy does not list, a spec change, an unlock, a review
   pre-approval and any delegation change are always a person's decision.
2. **Relay it exactly.** Give the campaign id, spec digest, cap in cents and refusal code, and
   the command below. Do not paraphrase the digest.

   ```sh
   tessera agent approve PROPOSAL_ID --expected-spec-digest DIGEST
   ```

3. **Do not answer for the person.** An answer you type is recorded as theirs. Answer a hosted
   agent's question only with what the person told you.
4. **Check whether it will wait.** `tessera_list_approval_delegations(status="active")` and
   `tessera_get_approval_delegation` show the terms (an agent seat sees the usage totals withheld).
   `tessera_unattended_authority()` says in one read what may run without a person
   (`may_run_unattended`) and what needs one (`requires_human`).
   A person can read this and the pending campaigns with
   [`tessera delegations`](delegated-approver.md#manage-delegations-from-the-command-line).
5. **Do not retry a refusal.** `outside_delegation`, `self_approval` and
   `self_approval_undeterminable` are final for that revision and digest. A repeat changes nothing.
6. **Resume by observation.** The proposal moves on the host's next pass.

### An off-platform agent as approver

> **An off-platform approver cannot approve a hosted agent's campaign.** It gets HTTP 409
> `self_approval_undeterminable`, inside a signed delegation or not. The intended path is the
> [delegated-approver service](delegated-approver.md); otherwise a person approves.

The approver seat may decide only on campaigns another principal submitted **outside a hosted
run**, for example a second off-platform agent's:
`tessera_delegated_approve_campaign(campaign_id, delegation_id, expected_revision,
expected_spec_digest, idempotency_key)`.

Why a hosted agent's campaign is refused: the agent submits from a run tree, and the server
compares that with the run lineage the approver declares. The MCP adapter declares none, so the
server cannot tell the two apart. The adapter reports this as
`Control API denied or rejected request (HTTP 409)` without the code; the code is in the control
API's own answer. The delegated-approver service runs under its own principal and declares its own
run tree. A run lineage is itself a caller's claim, so never invent one to get past the refusal
(**client rule**). What keeps an approver separate is its own principal, which is why S4 matters.
[Bounded autonomy](bounded-autonomy.md) describes the delegation model.

Two reads support this. Both are MCP tools, registered by enrolled scope or by `--campaign-tools`;
control checks the scope on every call.

| Tool | Route | Scope | Answer |
| --- | --- | --- | --- |
| `tessera_unattended_authority()` | `GET /projects/{id}/unattended-authority` | `campaign:read` | Active delegations, approver health, recent delegated decisions, `may_run_unattended`, `requires_human`. An agent seat sees other principals' reports and usage totals as withheld. |
| `tessera_delegation_pending_campaigns(delegation_id, offset=0, limit=50)` | `GET /approval-delegations/{id}/pending-campaigns` | `campaign:decide_delegated` | Campaigns waiting for a first approval, oldest first: id, revision, spec digest, cap, submit time, re-run flag and route. Never a name, spec or submitter. Empty unless the delegation is active. `limit` is 1 to 200. |

- **Listed is not approvable.** The list includes hosted agents' campaigns and does not say which
  ones they are. An off-platform approver is refused on those, as above, and the delegation may not
  cover others. `tessera_delegated_approve_campaign` decides.
- **The spec stays unreadable.** The list gives the revision and digest that an approval needs, but
  the credential still cannot read another principal's campaign.
- A peer seat normally has the first tool and must not have the second (S4).

## Results and sealed data

| Item | Peer seat, own campaigns | Owner seat, hosted agent's work |
| --- | --- | --- |
| Status | `tessera_get_campaign`, `tessera_campaign_stage_status` | Proposal `state`, log lines |
| Report | `tessera_campaign_report` | `last_reply`, `actions` |
| Receipt | `tessera_get_campaign_receipt`, `tessera_campaign_wave_receipts` | Receipt ids only |
| Outputs | `tessera_campaign_outputs`: metadata only | Not available |
| Budget | `tessera_campaign_budget`, `tessera_project_spend` | Spend today, caps |
| Bytes | Only disclosed public generated outputs | Never |

**Everything on the owner seat is reported by the host and is not proof** that a run did
anything. Never present it as verified. A verified number comes from a
[receipt](campaigns.md#receipt), and a person reads the receipt of a hosted agent's campaign.

An agent reads a receipt as a redacted view (`"view": "agent_redacted"`). `receipt_digest` names
the *stored* record; a digest recomputed over the view matches nothing.

### What already holds

A holdout partition is claimed once per scope. An approved declaration seals it: from then on
only a final stage that names it as its holdout may read it. The claim itself opens when that
final stage starts, and submit and approval then refuse any other campaign that declares the same
partition and scope. Before that, a second declaration can still be submitted; whichever final
stage starts first takes the claim, and the other fails with `holdout_already_claimed`. Date-sealed
windows are refused at every cut, and a hosted agent's policy refuses any call that names a
holdout or a sealed scope. See
[ADR 0068](decisions/0068-sealed-holdout-evaluation-stages.md) and
[ADR 0345](decisions/0345-sealed-window-by-date.md). `tessera_campaign_holdout_claims` lists only
your own campaigns' claims, so an empty list does not mean a partition is free.

### Client rules

- **H1. Sealed data never travels inward.** Never put holdout rows, labels or anything derived
  from them in a message, answer, context or A2A reference. The platform cannot detect it.
- **H2. A holdout score is terminal evidence.** The platform refuses a second claim. It cannot
  stop you from using the score to choose the next experiment. Do not.
- **H3. Never ask a hosted agent for a sealed scope.** It is refused, and the request is on
  record under the person's name.
- **H4. Relay codes, not guesses.** The adapter gives `HTTP 409` or an allowlisted code. Report
  that and let the person read the control API's own answer.
- **H5. The owner seat carries no bulk result reads.** This follows from S1, and keeps unredacted
  receipts and approver identities off agent seats.

## Failures and retries

### Idempotency

- Every write takes an idempotency key of 1 to 128 printable non-space characters. The same key
  and body replays the stored answer. The same key with a different body is refused with 409.
- **Always pass `idempotency_key` to the talk writes** (`tessera_agent_say`, `_answer`, `_pause`,
  `_resume`, `_stop`). Without one the adapter makes a random key. If the answer is lost, an
  identical call within 120 seconds of the key being made reuses it, so the retry is a replay.
  After that time, or after an answer or a refusal, the same words are a new request.
- A definite answer to a pause, resume or stop also clears the unresolved keys of the other two
  verbs for the same agent, and so does sending one whose own answer is lost. A pause after a
  resume is therefore always a new pause, never a replay of an earlier one.
- The adapter's memory is one server process and its newest 256 unresolved calls, so only your own
  persisted key survives a restart or the 120 seconds.
- When the outcome is unknown, the error (`ControlOutcomeUnknown` in the adapter) names the key,
  whether you gave it or the adapter made it. Persist it and repeat the identical request with it.
- Derive the key from the session, target and content, for example
  `say-<sha256(session|agent|text)[:32]>`. Persist it with the exact arguments **before** sending.
- A replay is not renewed authority: scope and destination are checked again, and the A2A peer
  verifies the grant again.
- In A2A, `messageId` is the key.

### Refusal or unknown

A **refusal** is a decision: change the request or hand it over. An **unknown** means the effect
may or may not have happened: resend the identical request with the same key.

| Observation | Class | Action |
| --- | --- | --- |
| MCP `HTTP 400`, `401`, `403`, `404`, `422` | Refusal | Fix the request or the seat. A 404 on a campaign also means "not yours". |
| MCP `HTTP 409` with a code, `outside_delegation` | Refusal | Final for this revision and digest. Hand it over. |
| MCP `HTTP 409` without a code on `tessera_delegated_approve_campaign` | Refusal | A hosted agent's campaign (`self_approval_undeterminable`), your own (`self_approval`), or a stale revision or digest. If the revision and digest are current, hand it over. |
| MCP `HTTP 409` on a write with `expected_revision` | Conflict | Re-read, decide again, use a **new** key. |
| MCP `HTTP 409` on a key you used before | Client bug | The arguments drifted. Restore the persisted ones. |
| MCP `Outcome unknown (…)` | Unknown | Read state, then resend the identical request with the key it names. |
| MCP `Control API unavailable: the connection failed` | Not sent | Resend with the **same** key. |
| MCP `Control API unavailable or invalid response` | Unknown | Repeat a read. For a write, read state, then resend with the **same** key. |
| A2A `-32602` | Refusal | In v0.152.1 this can also hide a control outage; see [version notes](#version-notes). |
| A2A `-32603` | Unknown | Resend the same `messageId` and content. |
| A2A HTTP 401, 413 | Refusal | Wrong bearer; envelope too large. |
| A2A task not found | Refusal | Wrong tenant, sender or project looks the same as absent. |

Retry an unknown at most five times, after 2, 4, 8, 16 and 32 seconds. Then report it.

### Recovery order

1. Read state: `tessera_agent_status`, `tessera_get_campaign` or A2A `GetTask`.
2. If the effect is there, record it and go on.
3. If not, resend the **identical** request with the **persisted** key.
4. If that is a stale-revision 409, re-read and decide again with a new key.
5. If you cannot read state, stop and report "unknown". Never "failed", never "done".

### Named cases

| Case | Rule |
| --- | --- |
| Timeout on `tessera_agent_say` | If `messages_not_yet_read` rose, it landed. Resending with the same key is safe either way. |
| Same text, new key | A second message: merged if the agent is busy, a second run if not. |
| Same text, no key | After a lost answer, a replay, if the same server process is still running. After a definite answer, a second message. |
| Hosted run stopped | It ends `stopped` and is never rerun. Send a new message for a new run. |
| Hosted run failed | Its log ends `state failed` with a code. Re-task with a new message and key; the old run is never rerun. |
| Hosted run crashed | The supervisor resumes it from its log. Do nothing. |
| Supervisor down, agent paused or killed | The `say` succeeds and queues; `messages_not_yet_read` grows and no run starts. Report it. Do not resend. |
| Campaign `blocked` | A person reconciles its grant. A cancel is recorded but waits for that. |
| Delegation lapsed mid-run | `paused_delegation_lapsed`: a person decides. |
| A2A task canceled | Final and idempotent; a late result is refused. It cancels the protocol task, **not** any campaign or hosted run. |
| A2A authority revoked | New and replayed messages are refused. `GetTask` and `CancelTask` still work. |
| Credential expired | Every call is 401 or 403. Replacing the token file atomically recovers without a restart. |

### After a restore

Control holds mutations after a restore. Saved cursors may lie past the restored head, and keys
sent after the backup are unknown to the restored database, so a resend would apply them again.
Re-read everything from `after=0`, and ask the person before resending any write made after the
backup.

## Version notes

Each row says what to test for, so it holds whichever version you talk to.

| When you see | Then |
| --- | --- |
| An unknown tool argument is refused before the call (v0.153.0) | Send declared argument names only. This is right for v0.152.1 too. |
| An MCP error saying the outcome is unknown and naming a key (v0.153.0) | Resend the identical request with that key. |
| A2A `-32603` for a control outage (v0.153.0) | Unknown, not refused. In v0.152.1 an error answer from control is `-32602`, "delegated authority unavailable": treat that text as unknown. |
| `state` is `waiting_campaign`, or `status` has `waiting_campaigns` or `last_run_outcome` | The supervisor parks runs on campaigns and also wakes the agent when one is approved, blocked, stopped or cancelled. A `harness_code` marks a run the harness ended: never a result. |
| `tessera_agent_wait` is in `tools/list` (after v0.153.0) | Wait with it. Without it, probe `tessera_agent_status` under W2 and let the client harness sleep between probes. |
| `tessera_unattended_authority` is in `tools/list` (after v0.153.0; the route is in v0.153.0) | It says what may run unattended and what needs a person. Without it, or if the route answers 404, use the delegation reads. |
| `tessera_delegation_pending_campaigns` is in `tools/list` (after v0.153.0; the route is in v0.153.0) | An approver seat can find campaigns and their digests. It still cannot approve a hosted agent's: the delegated-approver service does that. Without it, whoever submitted the campaign hands over the revision and digest. |
| `tessera-mcp` starts with `--agent-talk-tools --campaign-tools` (v0.153.0 and earlier) | S1 is not enforced there: it is a client rule. |
| An unknown outcome of a talk write that had no key (v0.153.0 and earlier) | A repeat without a key gets a new key and can apply the write twice. Always pass your own. |
| `tessera_campaign_results` is in `tools/list` | A compact digest exists for your **own** campaigns. Other principals' stay unreadable. |

Protocol and SDK pins are in the [compatibility matrix](compatibility-matrix.md).

## Open decisions

None of these exists today; each needs its own decision.

1. **Agent-attributed steering:** an agent scope and event of its own, framed to the hosted model
   as peer data. It would remove the owner seat and S2.
2. **Verified results of another principal's campaign:** an owner-signed read disclosure per
   campaign.
3. **A hosted-agent A2A skill,** only after item 1.
4. **Push,** which needs signing, delivery guarantees and a retry ledger. `tessera_agent_wait` is
   a bounded read, not push.

## Related

[Steering a campaign over MCP](mcp-steering.md),
[campaign client path](mcp-campaign-client-path.md),
[delegated approver](delegated-approver.md), [MCP client contract](mcp-client-contract.md),
[agent authority](agent-authority-interface.md), [provenance](agent-provenance-interface.md) and
[the agent loop](decisions/0203-agent-loop-runtime.md). The contract is exercised by
`tests/test_offplatform_platform_agent_interop.py`.
