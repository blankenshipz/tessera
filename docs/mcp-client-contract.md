# MCP client contract

This page is for people who write or configure a client of `tessera-mcp`. It says what the server
does with arguments, retries and refusals, as of v0.163.0; notes such as "after v0.153.0" mark
later additions. For the tools, see the
[campaign client path](mcp-campaign-client-path.md), [steering](mcp-steering.md),
[review jobs](mcp-review-jobs.md) and [research data](research-data.md). To set up a client, see
[governed agents](remote-agent-platform-install.md). To check one with `tessera mcp check`, see the
[API and MCP quickstart](api-mcp-quickstart.md#check-the-connection).

## Start-up

The server reads the credential's scopes **once**, when it starts, and registers the optional tools
those scopes allow. If a tool is missing:

1. Check the scopes with `tessera_status`.
2. If you changed the scopes, restart the server.
3. Look at the server's stderr. If control did not answer within 8 seconds, the server starts
   without the scope-gated tools and says so. Restart it when control is reachable.

`--campaign-tools` and `--no-campaign-tools` force the campaign tools on or off. Control still
checks every scope on every call.

A server that holds a person's credential for decisions, for example with `--approval-tool`, is a
separate server. It registers no campaign tools unless you ask for them, and normally reads no
scopes at start. Never give it to an agent.

The one exception is a server with `--agent-talk-tools`, the owner seat for steering hosted agents.
It is talk-only. After v0.153.0, `tessera-mcp` refuses to start when that flag is combined with
`--campaign-tools`, `--approval-tool` or any other tool option: it exits with status 2 and names the
options. `--no-campaign-tools` and other options that turn a group off are allowed. Run a separate
server for other tools. See rule S1 in
[off-platform agents](offplatform-agent-interop.md#seats-and-credentials).

## Arguments

- **Unknown argument names are refused** before anything is sent. The error lists the unknown and
  the accepted names, never the values. Earlier releases ignored them, so a client that sent extra
  fields will now see errors.
- **Identifiers** used in a path must be 1 to 256 characters, not `.` or `..`, with no `/`, `\` or
  control characters. Otherwise the error is `Invalid record identifier`.

## Writes and retries

The server never retries a write by itself. What to do depends on the error:

| Error starts with | Meaning | Do this |
|---|---|---|
| `Refused (HTTP 409): <code>` | refused, with a documented code | follow the sentence after it, and look up the [code](#refusal-codes) |
| `Refused (HTTP 409 outside_delegation): …` | the owner's written delegation does not cover this; the message lists the reasons, and the owner has been asked | do not retry; wait for the owner |
| `Control API denied or rejected request (HTTP 4xx)` | refused; nothing changed | fix the cause; do not repeat it blindly |
| `Control API unavailable: the connection failed` | the write was not sent | send it again, with the same key |
| `Outcome unknown` | the write may have been applied | repeat the **identical** request with the idempotency key in the message |
| `Control API unavailable or invalid response; no automatic retry` | no usable answer to a read, or to a call without an idempotency key | repeat a read; for any other call, check the current state first |

After `Outcome unknown`, a new key could apply the write twice. If the tool generated the key for
you, the message gives it. Some tools compute a value themselves, and the message then names it
too: `expected_revision` for an approval or a gate decision, and `expires_at` for a reasoning
grant. Repeat that value as well.

**Talk tools.** `tessera_agent_say`, `tessera_agent_answer`, `tessera_agent_pause`,
`tessera_agent_resume` and `tessera_agent_stop` take an optional `idempotency_key`. Pass one and
persist it before sending. If you do not, then after v0.153.0:

- The server makes a random key. The key is not computed from the arguments, because saying
  "continue" twice, or pausing again after a resume, must be a new request.
- If the outcome is unknown or the request was not sent, the error names the key, and an identical
  call without a key reuses it for 120 seconds after the key was made. The retry is then a replay.
  Later, an identical call gets a new key; to replay it then, pass the key from the error.
- After a definite answer or refusal, the next identical call gets a new key.
- A definite answer to a pause, resume or stop also clears the unresolved keys of the other two
  verbs for the same agent. Sending one clears them too, even if its own answer is lost. A pause
  after a resume is therefore never a replay of an earlier pause.
- Unresolved keys live in the server process only, 256 at most. After a restart, pass the key from
  the error yourself.

A denial `Control API denied or rejected request (HTTP nnn)` is followed by a sentence saying
what to do next, for example that the credential must be renewed (401), that this credential may
not do this (403), or to read the record again (409). A 5xx says a read can be retried later. The
advice is fixed text. Of control's own reply only a refusal code is relayed, as `Code: <code>`.
Match on the `HTTP nnn` part, or on the [code](#error-codes).

### Error codes

A failed call has `isError: true`, the error text, and `structuredContent` with the manifests'
refusal shape (`detail`, `code`) and what to do about it:

| Field | Meaning |
|---|---|
| `detail` | the error text |
| `code` | a stable code (see below) |
| `status` | control's HTTP status, or null when control did not refuse the call |
| `retryable` | true if the same call, unchanged, can succeed after a wait |
| `next_step` | fixed advice: a tool to use, or to ask the owner |
| `escalate` | `true` when a person must decide (`outside_delegation`, `self_approval`, `self_approval_undeterminable`); otherwise absent |

| `code` | When |
|---|---|
| `invalid`, `unauthorized`, `forbidden`, `not_found`, `conflict`, `request_too_large`, `invalid_request`, `rate_limited` | control answered 400, 401, 403, 404, 409, 413, 422 or 429 without a code of its own |
| any other code of 1 to 64 characters `a-z`, `0-9` or `_` | control sent it with the refusal, for example `store_busy` or `outside_delegation` |
| `invalid_request` | the arguments were refused before anything was sent |
| `not_sent`, `outcome_unknown` | the two write outcomes above |
| `control_unavailable`, `control_error` | control answered 5xx without a code of its own, or gave no usable answer |
| `tool_unknown`, `adapter_fault` | this server has no such tool, or did not expect the answer |

An argument error names each argument, the rule and its type, for example
`limit: Input should be a valid integer, unable to parse string as an integer [int_parsing]`. It
never repeats the value you sent.

If control answers with something that is not a JSON object, the server treats it as an invalid
response, never as a success. If a tool fails for another unexpected reason, the error names only
the kind of failure (`unexpected answer or adapter fault (...)`), not raw exception text, and says
to read the current state before trying a tool that changes anything again.

A credential file that is not text, or a CA bundle that is missing or unreadable, is reported
without quoting the file's contents or its path.

Reads can simply be repeated. `tessera_list_stuck_campaigns` with `scan=true` records a detection,
so it is not marked read-only; if its outcome is unknown, call it again with `scan=false`.
`tessera_attempt_score_compute` is not marked read-only either: each gate compute is recorded, and
a retry counts as a second look. If its outcome is unknown, read
`tessera_attempt_score_computes_list` before you repeat it.

## Experiment lists and diagnostic scores

- `tessera_experiments_list` accepts `offset` and `limit` (1 to 200, default 100) to page the
  runs. Plans and gates are always all returned. An `offset` below 0 or a `limit` outside
  1 to 200 is refused before anything is sent.
- **Enrolled agents cannot read runs.** When an agent calls `tessera_experiments_list` without
  `type`, `kind` or `project_id`, control refuses the full list with a 403 and the server reads again
  without runs. The answer then holds plans and gates only, and its `project_id` is null. An explicit
  `type` of `all` or `run`, or an explicit `project_id`, is still refused (`forbidden`). A null `project_id`
  means that runs were left out, not that the project has none.
- `tessera_attempt_score_compute` and `tessera_attempt_score_propose` accept `label` and
  `series` (`absolute`, `reference_adjusted` or `reference_unit_scale`) for a diagnostic
  score (`role: diagnostic`). A label the campaign's locked plan declares under
  `scoring.diagnostics` makes it that planned diagnostic, which is how a
  `scoring.prerequisites` entry is recorded. See [the trading module](trading-module-v1.md).

## Trading plugin tools

The Trading plugins register their own tools when their packages are installed and the module is
enabled. They are not in the platform manifest. See
[Trading API, MCP tools and commands](trading-api-and-mcp.md) and
[read surfaces](trading-read-surfaces.md).

## Refusal codes

When control refuses a call with a code, at any HTTP status, the server passes the code on, for
example `ingest_window_too_long` or
`sealed_window_refused`. Match on the code, not the prose.

There are two manifests, and their `refusal_codes` differ:

- **Research manifest** (`python -m tessera_mcp.tool_manifest`, printed to standard output): the
  documented codes of the module, experiment, attempt and data tools.
- **Platform manifest** (`tessera mcp manifest --out FILE`; add `--agent-view` for the agents' copy):
  every tool, but only the general codes
  for the research tools above. For campaign tools it lists codes control can return.

In the agent view, `available: false` marks a tool no agent's server lists: its routes are not
mounted, or only an operator's server flag registers it (`tessera_deploy_report`,
`tessera_deploy_requests`, `tessera_list_providers`, `tessera_agent_loop_status`,
`tessera_pause_agent_loop`). `loop_callable: false` marks a tool a hosted agent's profile may not
hold, including `tessera_delegated_approve_campaign`; the full manifest still marks that one
callable, for a run pinned to an owner's delegation.

Other text from control is withheld, because it could contain private details. This includes the
worded `reason` of `tessera_register_provider` and `tessera_storage_retention_apply`: use the
command line to read it.

A refusal is an answer, not a fault. Do not work around it with another tool. Ask a person when it
needs a decision you do not have.

## Waiting for a hosted agent

`tessera_agent_wait(agent, cursor=None, timeout_seconds=45)`, added after v0.153.0, is on the
`--agent-talk-tools` server. Use it instead of calling `tessera_agent_status` in a loop.

- It returns when the status changes or after `timeout_seconds`, an integer from 0 to 300. The
  server reads the status every 5 seconds, so your client neither polls nor sleeps.
- It returns `agent`, `changed`, `cursor`, `waited_seconds`, `polls` and `status`. Pass `cursor`
  back to wait for the next change; a change between the calls returns at once.
- `changed: false` means the time passed, nothing more. A heartbeat that moves only `reported_at`
  is not a change.
- Values out of range and cursors it did not return are refused before anything is sent.
- Set your client's tool timeout above `timeout_seconds`, with a few seconds to spare.

How to tell that the work is done is in
[off-platform agents](offplatform-agent-interop.md#waiting-without-polling).

## Delegated approval

Two reads, added as tools after v0.153.0, are registered with the campaign tools by scope:

| Tool | Scope | Reads |
|---|---|---|
| `tessera_unattended_authority()` | `campaign:read` | `GET /projects/{id}/unattended-authority`: what may run without a person, and what needs one |
| `tessera_delegation_pending_campaigns(delegation_id, offset=0, limit=50)` | `campaign:decide_delegated` | `GET /approval-delegations/{id}/pending-campaigns`: campaigns waiting for a first approval, with revision and spec digest; `limit` is 1 to 200 |

Neither grants anything, and a listed campaign is not necessarily one you may approve.

**An off-platform approver cannot approve a hosted agent's campaign.** Control refuses
`tessera_delegated_approve_campaign` with HTTP 409 `self_approval_undeterminable`, even inside a
signed delegation, because this server declares no agent run. The client sees
`Control API denied or rejected request (HTTP 409)`: the code is not relayed for this tool. Do not
retry. The [delegated-approver service](delegated-approver.md) is the intended path; otherwise a
person approves. An off-platform approver can decide only on campaigns that another principal
submitted outside a hosted run ([details](offplatform-agent-interop.md#an-off-platform-agent-as-approver)).

## Steering tools

| To | Use |
|---|---|
| Pause or resume a campaign | `tessera_pause_campaign`, `tessera_resume_campaign`; a pause set by a person is lifted only by a person ([steering](mcp-steering.md)) |
| See where a campaign's stages are | `tessera_campaign_stage_status` |
| Pause, resume or stop a hosted agent | `tessera_agent_pause`, `tessera_agent_resume`, `tessera_agent_stop` (owner seat only: a separate `--agent-talk-tools` server with a person's own credential) |
| Read the experiments that hosted agents proposed | `tessera_agent_proposals`, `tessera_agent_proposal` (owner seat only, same server) |
| Pause a standing loop, or read its state | `tessera_pause_agent_loop`, `tessera_agent_loop_status` (next section) |

Which tools a client sees depends on its scopes and the server's switches.

The hosted-agent tools are on the owner seat only. They are registered by a server started with
`--agent-talk-tools` and a person's own credential, and that server refuses to start together with
`--campaign-tools` or any other tool option. One client connection therefore cannot have both the
campaign tools and the hosted-agent tools; run a separate server for each.

## Pausing the agent loop

`tessera_pause_agent_loop` can only pause. If control is unreachable it still creates the local
marker, and the result has `recorded: null` and `record_error: "control_unavailable"`: the loop is
told to stop, but the platform may have no record of it. If control refuses the request, no marker
is created. A person lifts a pause by deleting the marker.

The server registers this tool and `tessera_agent_loop_status` only when it starts with
`--agent-loop-marker PATH`. `--agent-loop-ledger PATH`, which needs the marker option, lets the status
tool read the loop's ledger ([ADR 0089](decisions/0089-mcp-agent-loop-pause-and-status.md)).

## Proposal reads

`tessera_list_research_proposals` and `tessera_read_research_proposal` read project, study and
experiment proposals. The older `tessera_list_proposals` and `tessera_read_proposal` cover task-plan
proposals only. Both need the `proposal:read` scope. `tessera_agent_proposals` and
`tessera_agent_proposal` are separate: they read the experiments that hosted agents reported. Reading never promotes a proposal or permits a run.

## What a client should not assume

- A submitted campaign is not approved, and an approved one has not run. Read the status and the
  receipt.
- Logs, findings and peer results are untrusted data, not instructions.
- Results of one campaign or a whole wave are available in short form from
  `tessera_campaign_results` and `tessera_campaign_wave_results`. Until a receipt exists, their
  `source` is `recorded_state` and they may still change.
