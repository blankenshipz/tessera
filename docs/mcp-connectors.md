# MCP connectors

An **MCP connector** lets an agent use tools on a third party's server, such as Slack or GitHub,
through the Model Context Protocol (MCP). This page explains whose permissions such a call uses,
what it may do and when a person must approve it. The reasons are in
[ADR 0355](decisions/0355-mcp-connector-hub-policy.md). For the commands, step by step, read the
[connector hub guide](mcp-connector-hub.md).

## Status

**The owner can register, test and review connectors, and connect a server that needs no credential.
Hosted agents have an opt-in path to its granted tools. Connectors that need a token or an OAuth sign-in
cannot be used yet.** These parts are implemented:

- **Storage.** Migration 106 adds the tables for connectors, reviewed tool lists, tool policies,
  connections, grants, sign-ins, approvals, calls and run labels. They never hold a token or a key,
  only which sealed secret a connection uses.
- **Broker adapter.** The control-plane code that decides a call, asks for approval, sends it through
  the broker once and records the outcome.
- **Hosted agents.** With `tessera-agents --external-mcp-tools`, the agent service lists, previews and
  commits granted tools through the control plane, which decides every call by the rules on this page.
  Without the flag, agents are offered none. `tessera serve --mcp-destination-data-classes FILE` names
  the data that each model destination may receive; without it every call is refused. See
  [how hosted agents use connector tools](mcp-connector-hub.md#how-hosted-agents-use-connector-tools).
- **Control API.** All 22 [routes below](#routes).
- **Command line.** `tessera mcp-connectors` calls the same routes, except the sign-in callback.
- **Screens.** The [desktop and web pages](mcp-connectors-ui.md) for the same tasks, including
  [connections without a sign-in](mcp-connectors-ui.md#register-a-connection-without-a-sign-in), which only
  the root owner registers and confirms, and [grants](mcp-connectors-ui.md#grants). The mobile app
  [does less](mcp-connectors-ui.md#what-the-mobile-app-can-do).

With the [outbound MCP broker](mcp-broker.md) running and `tessera serve --mcp-broker-socket PATH`,
the connection test reads the tool list of a server that needs no credential. Without a broker the
test answers `broker_unavailable`.

What does not exist yet:

- signing in with OAuth: the broker cannot start a sign-in, exchange a code or revoke a token, so
  `oauth/start` answers `oauth_unavailable` and creates no connection;
- the link from [stored credentials](secret-custody.md) to the broker: it refuses every request that
  names a stored secret with `custody_unavailable`;
- use of a connection with a fixed token. The owner can record one, with the metadata of a sealed token,
  but the broker cannot use it for the reason above;
- proof that a person started a run. Every run of the agent service counts as unattended, which limits
  [personal connections](#whose-permissions-an-agent-uses);
- a way for the owner to settle a call whose outcome is unknown.

The rest of this page describes what the rules decide once that work is connected to them.

## Not the same as a research-data connector

| | Research-data connector | MCP connector |
| --- | --- | --- |
| Purpose | Brings dated rows into Tessera for research | Gives an agent a tool on an external server |
| Run by | The owner | An agent, within a grant |
| Can change things outside Tessera | No | Yes, if its tools can and a grant allows it |
| Can use one person's account | No | Yes |
| Read more | [Research data](research-data.md) | This page |

You may have both for one product, for example Snowflake. They use separate credentials.

## Whose permissions an agent uses

Each connection to an external service is one of two kinds.

| | Service account | Personal (user-delegated) |
| --- | --- | --- |
| Acts as | A bot or service identity | One named person; others see that person |
| Set up by | An owner | Only that person |
| Best for | All autonomous work | Narrow, time-limited exceptions |
| Destructive or financial tools | With approval for each call | Not available |
| Custom connectors | Available | Not available |
| Subtasks | May use it, never with more reach than the parent run | Never |

Without a grant, an agent has **neither**. A personal connection has further limits:

- The run must have been started by the connection's own person. If someone else started it, the
  call is refused with `delegator_mismatch`.
- A scheduled or campaign-started run may use it only if the grant allows unattended use, and then
  only to read.
- Its person must still have access to the project at every call.
- Only its person can approve a call. An owner cannot approve on their behalf.

What an agent reads through a personal connection may appear in run logs and reports that others in
the project can see.

## Grants

A grant gives one agent, in one project, the use of one connection.

- It selects either named tools or one class of tools. Nothing matches across connectors, agents or
  projects.
- It sets the most consequential effect allowed, a daily call limit and an expiry date. A grant on a
  personal connection lasts at most 30 days.
- Its terms do not change. To allow more, a person creates a new grant.
- Only a person can create or revoke one. For a service account, only the owner
  can. For a personal connection, only its person can create it; the owner can also revoke it.

A grant is one of several limits, and the strictest one always applies.

## Effect classes

Every tool has one class, based on the worst it can do.

| Class | Meaning |
| --- | --- |
| `read_only` | Changes nothing outside Tessera |
| `write_idempotent` | Changes something, and repeating it is safe |
| `write_external` | Visible to other people, or not safe to repeat |
| `destructive_or_financial` | Irreversible, administrative, or spends money |

Reading still has consequences: rows go to the agent's model destination, and a Snowflake query
spends warehouse credits.

Only the owner can change a tool's class: raise it at any time, or lower it, but never below the
catalog's floor. A tool on a custom connector starts as `destructive_or_financial`.

A generic tool, such as one that runs any SQL statement, can be lowered only as far as its
credential is itself limited. Checking the statement is not enough. Each connection records the
strongest class its credential allows: `read_only` for a role that can only read, or
`write_external` for a role that can also write to one schema.

The tool's class is shared by every connection of the connector, but the limit is not. On each
call, a generic tool counts as the worst of its recorded class, the catalog's floor and that
connection's limit. Lowering it to `read_only` for a read-only connection therefore does not lower
it on a connection that can write. On a connection with no limit it is always
`destructive_or_financial`.

## Involvement levels and approvals

The level is the most restrictive of the project's, the campaign's and the agent's. The table shows
a run that has read no external content; [taint rules](#after-an-agent-reads-external-content) add
approvals.

| Call | `hands_on` | `escalation` | `autonomous` |
| --- | --- | --- | --- |
| Read, service account | Owner approves | Allowed | Allowed |
| Read, personal, started by its person | That person approves | Allowed | Allowed |
| Read, personal, unattended with a grant for it | That person approves | That person approves | Allowed |
| `write_idempotent`, service account | Owner approves | Owner approves | Allowed; custom connectors need approval |
| `write_external`, service account | Owner approves | Owner approves | Owner approves, unless an owner relaxed this catalog tool |
| Write, personal, started by its person | That person approves | That person approves | That person approves |
| `destructive_or_financial`, service account | Owner approves | Owner approves | Owner approves; cannot be relaxed |

An approval covers one exact call, is used once and expires. An agent can never approve one.
Answering an agent's question (`ask_owner`) is not an approval.

These decisions always need a person, whatever the level: changing a connector, its credentials or
its grants; reviewing changed tools; loosening a tool's policy; and settling an uncertain write. For
the connector itself, its tool reviews and its tool policies, that person is the owner.

An approval that was not used in time is refused from that moment. It is recorded as `expired` when
approvals or connections are next listed, and so is a sign-in that was not finished.

## After an agent reads external content

Text from an external server may contain instructions meant to mislead the agent. Tessera therefore
labels a run once it has read any. The run and its subtasks keep the label.

| Rule | In plain words |
| --- | --- |
| T1 | Every later external write needs a person's approval, even where it was automatic before |
| T2 | If the run also read private data, every call on a different connection needs approval, even a read. A search query can leak what was read |
| T3 | The run can no longer use an authority to decide that was delegated to it |
| T4 | The run cannot write to shared memory. It can write a note, and whoever reads the note inherits the label |
| T5 | A result is refused if the agent's model destination may not receive that class of data |

All results from the catalog's tools count as private, so T1 and T2 both apply after the first one.

A run inherits the labels of another run when it reads that run's program notes, logged outputs,
run summary or handoff. The labels are logged with what was read, so a restart keeps them. Labels
that cannot be read count as the worst ones. Summaries and handoffs of a labelled run carry the tag
`external_taint`; a reader that cannot look up the run itself goes by the tag.

Notes are also copied to the control plane, where context search and the start-up brief find them.
A note found there names the run that wrote it, and the reader inherits that run's labels. If the
reader's host does not have that run's log, or the note names no run, the note counts as the worst
label. The same holds for a question to the owner, unless the tags of its run's records are known.
Notes copied before this rule already name their run, so they need no migration.

A labelled run also cannot write to the platform's own records, such as proposals and campaigns:
later runs would read that text without its label. The call is refused with `tainted_run`. If it
would submit a campaign specification that was already sent and whose outcome is not known, the
refusal is `submission_outcome_unknown` instead; nothing is sent in either case. The run can still
write a note, start a subtask, ask the owner a question or stop. Connector tools are not covered by
this rule; they keep the approval rules above. The run can also list the recorded findings of stuck
campaigns (`tessera_list_stuck_campaigns`), but not ask for a new scan, which is a record.

When a failed run is retried and the new goal quotes what an earlier attempt did, the new run starts
with that attempt's labels. A new run that is started by the owner's answer to an earlier run's
question starts with that run's labels, or with the worst label if its log is not on this host.

Labels belong to one organization and project. If a run id already has labels in another organization
or project, a call under that id is refused with `mcp_state_conflict` before it is sent, because its
result could not be labelled.

## When the outcome of a call is unknown

A connection can drop after a request was sent, and then nobody knows whether it took effect. The
agent is told exactly that (`tool_call_uncertain`), never success or failure. What happens next
depends on the tool's idempotency mode.

| Mode | What Tessera may do |
| --- | --- |
| `native` | Send again with the same key, because the server recognises repeats |
| `marker_reconcile` | Look for the call's marker with a read-only tool. Found means it succeeded. Provably absent means it may be sent again. Anything else waits for the owner |
| `none` | Never send again by itself. The call waits for the owner |

A waiting call has the code `outcome_unknown_needs_owner`. The owner checks the external service and
marks the call done or failed, or allows a retry; no route or command does this yet. Repeating a
finished call with the same key returns the recorded result and sends nothing. No catalog tool uses
`native`. A custom connector's tools are `none` unless the owner records otherwise.

## Verified catalog

"Verified" means that the entry was reviewed in this repository. It is not a claim about the vendor
or its server. The tool names are proposals until a real server's tool list is reviewed, and the
addresses are reserved example domains, so no entry reaches a real service as shipped.

An agent sees each tool as `mcp_<connector>_<tool>`, for example `mcp_slack_post_message`. Tools not
listed under `marker_reconcile` use `none`.

### Slack

| Effect class | Tools |
| --- | --- |
| `read_only` | `list_channels`, `read_channel_history`, `search_messages`, `lookup_user` |
| `write_idempotent` | `add_reaction`, `set_channel_topic` |
| `write_external` | `post_message`, `update_message`, `upload_file`, `send_direct_message` |
| `destructive_or_financial` | `delete_message`, `archive_channel`, `invite_user`, `remove_user`, `admin_update_user` |

Uses `marker_reconcile`: `post_message`.

### Snowflake

| Effect class | Tools |
| --- | --- |
| `read_only` | `select_rows`, `show_objects`, `describe_object`, `list_query_history` |
| `write_idempotent` | `upsert_scratch_rows` |
| `write_external` | `insert_rows` |
| `destructive_or_financial` | `execute_sql`, `create_object`, `alter_object`, `drop_object`, `delete_rows`, `update_rows`, `merge_rows`, `copy_into`, `grant_privilege`, `revoke_privilege`, `resize_warehouse` |

Uses `marker_reconcile`: `upsert_scratch_rows`, `insert_rows`, `execute_sql`, `create_object`, `alter_object`, `drop_object`, `delete_rows`, `update_rows`, `merge_rows`, `copy_into`, `grant_privilege`, `revoke_privilege`, `resize_warehouse`.

### GitHub

| Effect class | Tools |
| --- | --- |
| `read_only` | `get_repository`, `get_file_contents`, `search_code`, `list_issues`, `list_issue_comments`, `list_pull_requests`, `get_pull_request` |
| `write_idempotent` | `add_labels` |
| `write_external` | `create_issue`, `create_pull_request`, `add_issue_comment` |
| `destructive_or_financial` | `merge_pull_request`, `delete_branch`, `update_repository_settings` |

Uses `marker_reconcile`: `create_issue`, `create_pull_request`, `add_issue_comment`.

### Linear

| Effect class | Tools |
| --- | --- |
| `read_only` | `list_teams`, `list_projects`, `list_issues`, `get_issue`, `list_comments` |
| `write_external` | `create_issue`, `update_issue`, `create_comment` |
| `destructive_or_financial` | `delete_issue` |

Uses `marker_reconcile`: `create_issue`, `create_comment`.

`execute_sql` is the only tool whose floor (`read_only`) is below its class. Every Snowflake tool is
marked as metered, because each statement may spend credits.

### Reserved names

Module ids `mcp` and `mcp.*`, and tool names that start with `mcp_`, belong to connectors. A
[domain module](research-modules.md) whose tool manifest uses one is refused when it is loaded:
`manifest_reserved_module` for the module id, `manifest_reserved_name` for a tool name. This keeps a
module's tool from passing as a connector's.

## Routes

These are the routes of the contract `mcp-hub-contract/1`. An agent, worker or service credential
gets 403 on all of them except the callback, which takes no credential. Hosted agents have
[three routes of their own](mcp-connector-hub.md#agent-routes).

In the table, a **person** is the owner or someone the owner enrolled, and **the owner** is the
service's own owner credential. Everyone else's personal records answer 404. A decision that belongs
to someone else answers 409 with a [code](#refusal-codes). The call audit covers everyone in the project,
so an enrolled person gets 403 `forbidden` for it, also when they filter for their own calls. The project
labbook, the agent notebook and the exports [leave out the same records](mcp-connector-hub.md#audit-external-calls).

| Route | Access |
| --- | --- |
| `GET /mcp-connectors` | A person |
| `GET /mcp-connectors/{connector}` | A person |
| `POST /mcp-connectors` | The owner |
| `POST /mcp-connectors/{connector}/admit` | The owner |
| `POST /mcp-connectors/{connector}/revoke` | The owner |
| `POST /mcp-connectors/{connector}/test` | A person |
| `GET /mcp-connectors/{connector}/snapshots` | A person |
| `POST /mcp-connectors/{connector}/snapshots/{snapshot}/review` | The owner |
| `PUT /mcp-connectors/{connector}/tool-policy` | The owner |
| `GET /mcp-connections` | The owner; a personal connection's own person |
| `POST /mcp-connections` | The owner |
| `POST /mcp-connections/{connection}/confirm` | The owner, who also created it |
| `POST /mcp-connections/{connection}/revoke` | The owner; a personal connection's own person |
| `POST /mcp-connectors/{connector}/oauth/start` | A person; `service_account` only by the owner |
| `POST /mcp-oauth-flows/{flow}/confirm` | A person; only the one who started the flow |
| `GET /mcp-oauth/callback` | No sign-in; accepts only a live, single-use `state` with the cookie of the browser that started |
| `GET /projects/{id}/mcp-grants` | The owner; for a personal connection, its person |
| `POST /projects/{id}/mcp-grants` | The owner; for a personal connection, only its person |
| `POST /projects/{id}/mcp-grants/{grant}/revoke` | The owner; for a personal connection, its person |
| `GET /projects/{id}/agent-tool-approvals` | The owner; the connection's person where their approval is required |
| `POST /projects/{id}/agent-tool-approvals/{approval}/decide` | The owner; for a personal connection, only its person |
| `GET /projects/{id}/mcp-calls` | The owner; anyone else gets 403 `forbidden` |

Bodies are closed: an unknown field is refused with 422. Every `POST` and `PUT` needs an
`Idempotency-Key`. No answer contains a token, an authorization code or a PKCE verifier. The
sign-in `state` appears only inside the `authorization_url` given to the person who started it. An
approval shows its arguments with secrets removed, and `mcp-calls` shows only their digest.

The approval rule `always` is refused with `approval_rule_unsupported`. Use `default`, which
follows the [table of approvals](#involvement-levels-and-approvals), or `relaxed`.

### The sign-in callback

`GET /mcp-oauth/callback` is where a provider returns the browser. It always shows the same page, so
it never says whether a sign-in worked. A `state` works once, for ten minutes, and only in the browser
that started the sign-in. `oauth/start` gives that browser an `HttpOnly`, `SameSite=Lax` cookie for this
path only, marked `Secure` when the callback is HTTPS. A callback opened in another browser does nothing
and uses nothing up, so the right browser can still finish.

- **Web interface:** it passes the cookie on, and the sign-in finishes in the same browser.
- **Desktop app:** it opens the sign-in in a window of its own, whose in-memory session holds the cookie.
  If a provider refuses embedded windows, use the web interface.
- **Command line:** no browser holds the cookie, so the sign-in cannot be finished.

A sign-in started before the upgrade to this binding has no cookie. Start it again.

The address may be called 20 times a minute from one network address, then it answers 429. Behind a
reverse proxy, all browsers can count as one address.

For sign-ins through the [web interface](web-interface.md), set `--mcp-oauth-origin` to the origin at
which people use it. It must be HTTPS, or HTTP on loopback. The default is `--public-origin`, else `http://127.0.0.1:PORT`.
Tessera hides the query in its own access log; do the same in the log of any proxy in front of it.

## Refusal codes

These are the codes in the same contract. "Goes to a person" means that the refusal is meant to be
handed to someone who can act on it.

| Code | Meaning | Goes to a person |
| --- | --- | --- |
| `invalid_record` | A recorded fact is missing, unknown or malformed. | No |
| `connector_not_active` | The connector is a draft, only admitted, or revoked. | No |
| `connector_degraded` | The connector is degraded, so only reads are allowed. | No |
| `connector_quarantined` | The connector or tool changed and awaits human review. | Yes |
| `human_required` | Only a person may do this; an agent never can. | No |
| `below_catalog_floor` | The effect class is lower than the catalog allows. | No |
| `structural_limit_required` | A generic tool is lowered only as far as its credential itself is limited. | No |
| `name_conflicts_sealed_policy` | The tool's name matches the sealed policy; it is held until the owner sets an alias. | No |
| `custody_unavailable` | This host has no secret custody, so nothing can connect. | No |
| `tainted_run` | The run read untrusted or private external content. | Yes |
| `memory_write_tainted` | A tainted run may not write memory. | No |
| `data_class_refused` | The destination does not admit this result's data class. | No |
| `approval_required` | A person must approve this exact call first. | Yes |
| `approval_denied` | The approver denied this call. | No |
| `approval_expired` | The approval was not given or not used in time. | No |
| `no_grant` | No grant covers this call. | No |
| `grant_invalid` | The grant's recorded terms are not valid. | No |
| `grant_revoked` | The grant was revoked. | No |
| `grant_expired` | The grant has expired. | No |
| `grant_mismatch` | The grant is for another agent, project or connection. | No |
| `grant_quota_exceeded` | The grant's daily call quota is used up. | No |
| `tool_not_allowed` | The tool is disabled, not pinned or not granted. | No |
| `connection_not_active` | The connection is not active. | No |
| `connection_secret_unhealthy` | The connection's secret is not healthy. | No |
| `mcp_scope_required` | The agent does not hold the mcp_tools scope. | No |
| `agent_destination_mismatch` | The agent called from another model destination. | No |
| `effect_above_ceiling` | The tool's effect is above a recorded ceiling. | No |
| `delegator_mismatch` | The run is not on behalf of the person whose connection it would use. | Yes |
| `delegator_access_lost` | The connection's person no longer has project access. | No |
| `unattended_not_granted` | The grant does not allow this without a person present. | No |
| `subtask_not_narrower` | A subtask may not exceed its parent. | No |
| `subtask_user_delegated` | A subtask never uses a personal connection. | No |
| `user_delegated_unavailable` | Personal connections are not available for this call. | No |
| `approver_not_delegator` | Only the connection's person may approve this. | No |
| `owner_only` | Only an owner may do this. | No |
| `self_approval` | An agent may not approve its own call. | Yes |
| `self_approval_undeterminable` | Whether this is self-approval is unknown. | Yes |
| `killed` | The kill switch is on. | No |
| `run_stopped` | The run was stopped. | No |
| `run_paused` | The run is paused. | No |
| `budget_exceeded` | The run's budget is used up. | No |
| `already_committed` | This key already ran; the first recorded result is returned. | No |
| `idempotency_key_reused` | This key was already used with other arguments. | No |
| `invalid_transition` | The event is not possible in the call's recorded state. | No |
| `tool_call_uncertain` | The call may or may not have taken effect. | No |
| `outcome_unknown_needs_owner` | The owner must mark this call done, failed or retry. | Yes |

## Limits

- Nothing here has called an external server. The tests use a scripted server and, for sign-ins, a
  scripted provider.
- An allowed or approved call is not proof that it ran.
- Comparing a server's tool list with the reviewed one would reveal a changed description, not
  changed behaviour.
- The labels are deliberately coarse, so they ask for approvals that turn out to be unnecessary.
- They do not stop an agent that read misleading text from writing a misleading report. Tessera does
  not claim to detect such text.
- Someone who controls an agent host can act as every agent on it. Prefer a dedicated host for
  agents that use personal connections.
- The first version supports only servers reached over HTTPS (Streamable HTTP). Servers that run as a
  local process are not supported.
