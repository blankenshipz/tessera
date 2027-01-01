# Tool access and refusals for hosted agents

This page says which control-plane tools a [hosted agent](../hosted-agents.md) can use, how it gets
one, and what it is told when a call is refused.

## How an agent gets a tool

A hosted agent can call a tool only when all of these are true:

1. **The tool is in the registry.** The control plane builds its tool registry from its own routes
   and from the MCP tool table.
2. **The registry marks it as callable by a run** (`loop_callable: true`) **and mounted**
   (`available: true`). The list is `LOOP_CALLABLE_TOOLS` in
   `src/tessera_control/tool_registry_platform.py`. It is reviewed by hand.
3. **The agent's profile names it.** There are no wildcards and nothing is added because it exists;
   a few loop tools, such as `wait_for_campaign`, follow from a tool the profile names.
4. **The agent's credential has the scope**, and the agent's policy allows the call.

Adding an MCP tool alone does nothing for a hosted agent: the hosted loop calls the control plane
directly and does not use the MCP server. Agents that connect
[over MCP](../mcp-client-contract.md) get their tools from their credential's scopes instead.

A profile that names a tool the agent may not have is refused as a whole, before a run starts, with
`toolset_refused` and a code: `owner_only` for an owner's tool, `tool_not_allowed` for any other.

The operator's copy of the registry is
[`platform-agent-manifest.json`](platform-agent-manifest.json). It depends only on the release: two
builds of the same code are byte for byte the same, wherever they run. Regenerate it with every
upgrade; see [the files of a hosted agent](../hosted-agents.md#files).

## The host's credential

All agents of a host use the host's one credential. Enroll it with
`scripts/enroll_local_mcp.py --hosted-agent`, which grants these scopes:

| Kind | Scopes |
|---|---|
| Reads | `artifact:read`, `budget:read`, `campaign:logs`, `campaign:read`, `context:read`, `data:read`, `experiments:read`, `notebook:read`, `proposal:read`, `results:read`, `review:read`, `snapshot:read` |
| Its own work | `campaign:submit`, `campaign:cancel`, `proposal:create`, `loop:pause`, `model_spend:read`, `model_spend:record` |

Every other scope is opt-in, with its own option:

| To let an agent | Add | Scopes |
|---|---|---|
| propose experiments | `--allow-experiment-proposals` | `experiments:propose` |
| record observations | `--allow-observations` | `observation:create` |
| request reviews | `--allow-review-requests` | `review:request` |
| submit review jobs | `--allow-review-jobs` | `review:submit` |
| request authority, and use a grant a person issued | `--allow-authority` | `authority:request`, `authority:consume` |

- **Only `--hosted-agent` grants this set.** Enrollments without it are as narrow as before, and the
  helper refuses it for an `a2a:` peer seat and together with `--allow-delegated-decisions`. For a
  narrower host, leave it out and name each option.
- **A scope is wider than the tools.** `data:read` and `experiments:read` also cover API routes that no
  hosted agent is given, such as cut export and attempt scores. The registry and the host's policy
  keep those from the agent, and the control plane still withholds sealed data as before. Keep the
  token with the host: do not use it for an MCP client or another service.
- **Scopes never change after issue.** An upgrade or a renewal adds none. If the host prints
  `warning: credential_scopes_missing` at start,
  [replace the credential](../../deploy/remote-agent-platform/README.md#replacing-the-hosts-credential).
  The host still runs; calls to the tools it counts are refused with `forbidden`.

## What a hosted agent can be given

Besides the campaign, review-job and loop tools, a profile can name:

| Group | Tools | Scope |
|---|---|---|
| Experiment planning | `tessera_experiments_list`, `tessera_experiment_status`, `tessera_experiment_schema`, `tessera_experiment_validate` | `experiments:read` |
| | `tessera_experiment_propose`, `tessera_experiment_propose_version` | `experiments:propose` |
| Attempt ledger, reads | `tessera_attempt_programs_list`, `tessera_attempt_program_status`, `tessera_attempt_budget`, `tessera_attempts_list`, `tessera_attempt_status`, `tessera_attempt_enrollment_proposals_list`, `tessera_attempt_enrollment_proposal_get`, `tessera_attempt_split_binding` | `experiments:read` |
| Campaign diagnosis | `tessera_campaign_retries`, `tessera_list_stuck_campaigns` | `campaign:read` |
| Disclosed output | `tessera_read_generated_output` | `context:read` |
| Research data, metadata only | `tessera_data_connectors`, `tessera_data_storage`, `tessera_data_requests`, `tessera_data_request`, `tessera_data_journal`, `tessera_data_verify_log`, `tessera_data_cut_availability`, `tessera_data_snapshot_availability`, `tessera_data_plan_fold_cuts`, `tessera_data_fold_cuts`, `tessera_data_licence_policies`, `tessera_data_licence_policy` | `data:read` (the two fold-cut tools also need `experiments:read`) |
| Research records | `tessera_propose_research`, `tessera_list_research_proposals`, `tessera_record_observation`, `tessera_request_review` | `proposal:create`, `proposal:read`, `observation:create`, `review:request`, in that order |
| Authority | `tessera_request_authority`, `tessera_delegation_escalations`, `tessera_unattended_authority` | `authority:request` for the first, `campaign:read` for the others |
| Memory records | `memory_search`, `memory_read`, `memory_write`, `memory_archive` | `loop:pause` |
| Context | `context_search` | `loop:pause`; a source that needs another scope is named in `withheld` |
| Question to the owner | `request_decision` | `loop:pause` |
| The run itself | `read_run_output`, `describe_capabilities` | none: the agent's host answers them |

Some of these have limits of their own:

- `tessera_experiments_list` needs a `type`, `plan` or `gate`. Other types are not offered.
- A proposed experiment stays a draft; the agent cannot lock it. A research proposal, an observation
  and a review request change nothing until a person acts on them.
- `tessera_request_authority` records a request and grants nothing. Only a person issues a grant.
  The agent can ask only for its own credential, and that credential also needs
  `authority:consume` (and `model_spend:record` for model-spend authority). Without them the
  request is refused with HTTP 403.
- `memory_write` creates a record from `kind`, `title` and `body`, or changes the one `memory_id`
  names at the `expected_revision` the agent read. A `lesson`, `anti_pattern` or `decision` without
  `evidence_refs` is kept as a `hypothesis`. The answer has `quota_warning: true` from 80% of the
  project's quota or of a kind's cap (named in `quota_warning_kinds`), and `memory_archive` frees
  quota at once. A record that the owner pinned or archived is refused: write a new one that names
  it in `supersedes`. The host fills in which run and agent wrote a record.
- `request_decision` puts a question in the [owner's inbox](../owner-inbox.md) and returns the inbox
  item. It never returns a grant, and the run goes on. A `deadline` can declare `on_timeout`: `wait`,
  `stop` or `continue_without`; the control plane accepts nothing else.
- `read_run_output` pages through a tool output the project's runs logged on the same host, by the
  `output_id` or `sha256` that a shortened result gives. A page can be shorter than `limit`; the next
  one starts at `next_offset`.
- `describe_capabilities` lists the run's tools, limits, caps and involvement level, and for every
  other tool the refusal code, the reason and the next step. The level is the one
  [that applies to the run](../involvement-levels.md#which-level-applies). While the control plane
  reports none, for example an older release, it shows `hands_on` with `reported: false`.
- `read_memory` and `write_memory` go on working with the host's own key and value memory.
- The data tools return connectors, requests, counts, digests and times, never rows.

## What a hosted agent is never given

| Tools | Why |
|---|---|
| `tessera_experiment_judge`, `tessera_experiment_delegated_decision`, locking or withdrawing a version | an agent that proposes work must not judge or decide it |
| `tessera_submit_campaign_wave` | it submits many campaigns in one call, past the host's cap on each one; the agent submits campaigns one at a time |
| every owner tool, such as `tessera_approve_campaign` | only the owner may do this |
| `tessera_delegated_approve_campaign` | a hosted agent submits campaigns, so it may not approve them; that is the work of a [delegated approver](../delegated-approver.md) |
| `tessera_data_cut_export`, `tessera_data_sealed_windows`, attempt scores | they could show held-out data or results, or the host's policy refuses them |
| proposals that write to the attempt ledger or to research data | a person or an MCP-enrolled agent makes them |
| `tessera_data_availability_check` | it fails with a server error on a version 1 campaign spec |
| tools whose routes are not mounted, or that need an operator's server flag | the control plane does not serve them to agents |

## What a refused call answers

A refusal is a normal answer. It tells the agent what happened and what to do next:

```json
{
  "code": "outside_delegation",
  "status": 409,
  "retryable": false,
  "next_step": "The owner's delegation does not cover this. Do not retry: ask the owner to decide, or request authority with tessera_request_authority.",
  "escalate": true
}
```

| Field | Meaning |
|---|---|
| `code` | a stable code: 1 to 64 characters `a-z`, `0-9` or `_` |
| `status` | the HTTP status, or null when none is known. A hosted run's log keeps no status, so its model always sees null; the code of the status is still given |
| `retryable` | true if the same call, unchanged, can succeed after a wait |
| `next_step` | fixed advice for the code |
| `escalate` | true when a person must decide; otherwise absent |

Over MCP the same fields are in `structuredContent`, with the error text as `detail`; see
[error codes](../mcp-client-contract.md#error-codes).

**Server text is never relayed.** Error text from the control plane could hold private data or
instructions. Only a value with the shape of a code is passed on. Every word of `next_step` is
written in `src/tessera_control/tool_refusals.py`.

A hosted agent's model gets these fields and a fixed `detail`, "The call was refused.". This holds for
every refusal, also one the agent's own host made, and for the summary of older turns. The run log
keeps the original text for the operator.

**Identifiers in a path.** An argument that is part of a route's path, such as `program_id`, must be
a string of 1 to 256 characters without `/`, `\` or control characters, and not `.` or `..`. The
hosted loop refuses any other value with `invalid_request` and sends nothing: otherwise a slash in an
identifier could name another route.

### Codes with advice of their own

| Code | Retry the same call? | Next step |
|---|---|---|
| `outside_delegation` (`escalate`) | no | The owner's delegation does not cover this. Do not retry: ask the owner to decide, or request authority with tessera_request_authority. |
| `self_approval` (`escalate`) | no | You may not decide on your own proposal. Do not retry: ask the owner to decide. |
| `self_approval_undeterminable` (`escalate`) | no | You may not decide on your own proposal. Do not retry: ask the owner to decide. |
| `owner_only` | no | Only the owner may do this. Do not retry: ask the owner. |
| `lock_escalated` | no | Only the owner may lock this version. Do not retry: ask the owner. |
| `budget_exceeded` | no | The budget does not cover this. Do not retry: lower the cost, or ask the owner. |
| `cursor_moved` | no | The state changed since that cursor: read again without as_of_cursor, for example with tessera_experiments_list, and use the new cursor. |
| `preview_stale` | no | The preview no longer applies: preview again and commit the new digest. If it still refuses, ask the owner. |
| `preview_expired` | no | The preview no longer applies: preview again and commit the new digest. If it still refuses, ask the owner. |
| `preview_used` | no | The preview no longer applies: preview again and commit the new digest. If it still refuses, ask the owner. |
| `cursor_unstable` | yes, after a wait | The state kept changing during the read: wait before retrying, or ask the owner. |
| `agent_ops_rate` | yes, after a wait | It is too soon for this: wait before retrying, or ask the owner. |
| `agent_ops_too_soon` | yes, after a wait | It is too soon for this: wait before retrying, or ask the owner. |
| `hang_too_early` | yes, after a wait | It is too soon for this: wait before retrying, or ask the owner. |
| `store_busy` | yes, after a wait | The control API failed or is not ready: a read can be retried later. If it persists, ask the owner. |
| `tool_unknown` | no | This server has no such tool: use a listed one, or ask the owner. |
| `not_sent` | yes, after a wait | Nothing was sent: repeat the identical call with the same idempotency key once control is reachable. If it persists, ask the owner. |
| `outcome_unknown` | no | The write may have been applied: repeat the identical request only with the idempotency key in the message, or ask the owner. |
| `tool_transport_failed` | no | No readable answer came back, so a write may have been applied: read the current state before you send it again. If it persists, ask the owner. |
| `agent_cap_model_day` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_cap_model_call` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_cap_campaign` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_cap_compute_day` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_cap_compute_week` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_cap_concurrency` | no | This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for less, or ask the owner. |
| `agent_policy_unavailable` | yes, after a wait | The agent's own limits or records could not be read: wait before retrying. If it persists, ask the owner. |
| `agent_proposal_submitted` | no | This was already submitted: read its status instead, for example with tessera_list_campaigns. |
| `submission_outcome_unknown` | no | This exact specification was already sent and may have created the campaign: do not send it again. Look for it with tessera_list_campaigns. |
| `infra_retry_in_place` | no | The platform is already retrying this work in place: wait for that campaign instead of running the work again. tessera_campaign_retries shows the retry. |
| `sealed_partition` | no | Held-out data is off limits to agents: leave it out of the call, or ask the owner. |
| `not_own_campaign` | no | An agent acts only on campaigns it submitted itself: ask the owner about any other. |
| `agent_ops_reason` | no | The reason must be short plain words (letters, digits, spaces and ordinary punctuation): write it again, or ask the owner. |
| `agent_retry_not_infra` | no | An agent may not retry this stage: its failure or its used retries rule that out. Do not ask again: ask the owner. |
| `agent_retry_budget` | no | An agent may not retry this stage: its failure or its used retries rule that out. Do not ask again: ask the owner. |
| `agent_retry_mode` | no | A retry re-runs only the failed stages and names its cap in budget_cap_cents: correct the call, or ask the owner. |
| `memory_key_cap` | no | The program memory holds its limit of keys: update an existing key, or ask the owner. |
| `memory_revision_conflict` | no | The record changed since you read it: read it again with memory_read, then send your change with the new revision. If it still refuses, ask the owner. |
| `memory_deleted` | no | The owner deleted this record: do not restore its text. Write a new record with memory_write only if you have something new to say, or ask the owner. |
| `memory_pinned` | no | The owner pinned this record, so an agent cannot change or archive it: write a new record with memory_write that names it in supersedes, or ask the owner. |
| `memory_owner_archived` | no | The owner archived this record, so an agent cannot change or reactivate it: write a new record with memory_write only if you have something new to say, or ask the owner. |
| `memory_quota_exceeded` | no | The project's memory is full: find records you no longer need with memory_search, archive them with memory_archive, then write again. If you need them all, ask the owner. |
| `decision_request_quota_exceeded` | no | Too many of your questions already wait for the owner: go on with other work, and do not ask the owner more until some are decided. |
| `run_output_not_found` | no | No logged output of this project has that id: use the output_id of a tool result, run the original read again, or ask the owner. |
| `tool_not_allowed` | no | This run was not given that tool: describe_capabilities shows the ones you have. Ask the owner to add it to your profile if you need it. |
| `tool_unavailable` | no | This control plane does not serve that tool: use another one shown by describe_capabilities, or ask the owner. |
| `wait_unavailable` | no | This run has no time left to wait: end it. You are woken when the campaign is approved, blocked or ends. If that is not enough, ask the owner. |

### Codes of an HTTP status

Used when control sent no code of its own. Any code that is not listed above also gets the advice of
its status.

| Status | Code | Retry the same call? | Next step |
|---|---|---|---|
| 400 | `invalid` | no | The request was refused as invalid: check the values against this tool's description. If they are right, ask the owner. |
| 401 | `unauthorized` | no | The credential is not accepted (expired, revoked or wrong): it must be renewed; retrying cannot help. Ask the owner to renew it. |
| 403 | `forbidden` | no | This credential may not do this: tessera_status shows its scopes. Do not retry. Ask the owner if you need the access. |
| 404 | `not_found` | no | No such record is visible to this credential: check the id with the matching list tool, for example tessera_experiments_list or tessera_list_campaigns. |
| 409 | `conflict` | no | The record's current state does not allow this, or the idempotency key was used for another request: read the record again before retrying. If it still refuses, ask the owner. |
| 413 | `request_too_large` | no | The request is larger than the control API accepts: send less, or ask the owner. |
| 422 | `invalid_request` | no | The arguments failed validation: check them against this tool's input schema. If they are right, ask the owner. |
| 429 | `rate_limited` | yes, after a wait | The control API is limiting requests: wait before retrying. If it persists, ask the owner. |
| 5xx | `control_unavailable` | yes, after a wait | The control API failed or is not ready: a read can be retried later. If it persists, ask the owner. |

A code with neither gets: "Do not repeat the call unchanged: read the current state first, or ask the owner."
