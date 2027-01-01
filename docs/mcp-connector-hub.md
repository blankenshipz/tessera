# Third-party MCP connector hub

The hub is the part of the control plane that registers MCP servers run by others, records who may
use them, and audits each call. This page is the procedure for operators and the reference for
developers who call its API.

| Page | Covers |
| --- | --- |
| This page | Commands, routes, errors, audit and incident steps |
| [MCP connectors](mcp-connectors.md) | The rules: whose permissions apply, the approval table, taint, the catalog, reserved names and every refusal code |
| [Outbound MCP broker](mcp-broker.md) | The separate process that contacts the servers, and its deployment |
| [Secret custody](secret-custody.md) | How tokens are sealed on the broker's host |

For a first trial from registration to cleanup, follow
[connecting an external MCP tool safely](connect-external-mcp-tool.md).

## What works today

| Step | State |
| --- | --- |
| Register, admit, revoke | Works |
| Test, discover tools, review a tool list, set tool policies | Works for a server that needs no credential, with the broker running |
| OAuth sign-in | The routes exist. The broker cannot start a sign-in yet, so they answer `oauth_unavailable` |
| A connection to a server that needs no credential | Works: [the owner registers and confirms it](#register-a-connection-without-a-sign-in) |
| A connection with a fixed token | Can be recorded, but not used: the broker does not open sealed tokens yet (`custody_unavailable`) |
| Grants and approvals | Work on a confirmed connection |
| Calls by agents | Off by default. The agent service offers granted tools when it runs with [`--external-mcp-tools`](#turn-it-on). A tool must be granted first, and a grant needs a confirmed connection |
| Settling an unknown outcome | Not available: no route or command does it |

So an agent can use **a custom server that needs no credential**, once you have connected, confirmed and
granted it and [turned the tools on](#turn-it-on). **No connector that needs a token or an OAuth sign-in
can be used yet**, and that includes every catalog connector. Sections below that depend on a missing
step say so. The tests use a scripted server, not a real one.

## Not a research-data connector

A [research-data connector](research-data.md) brings dated rows into Tessera, is run by the owner and
changes nothing outside. An MCP connector gives an agent a tool on someone else's server, and that tool
may change things there. The two share no credentials, permissions or commands: `tessera data` manages
the first kind and `tessera mcp-connectors` the second. See the
[comparison](mcp-connectors.md#not-the-same-as-a-research-data-connector).

## Before you start

1. Deploy the [broker and its egress proxy](mcp-broker.md#deploy-with-systemd). Add the server's hosts
   to the proxy's allowlist. The connector has its own list too, and both must allow the host.
2. Start the control service with the broker's socket:

   ```sh
   tessera serve --mcp-broker-socket /run/tessera-mcp-broker/broker.sock
   ```

   Add this option to your usual `serve` options. The control service must be able to open the socket;
   [the units as shipped](mcp-broker.md#deploy-with-systemd) allow only the broker's own user and root.
   Without a broker everything can still be recorded, and a test answers `broker_unavailable`.
3. Have an owner header file, as for other [owner commands](cli-reference.md).

The examples below leave out two options that every command takes: `--owner-header FILE`, which is
required, and `--control-url`, which defaults to `http://127.0.0.1:8765`.

## Register and review a connector

Only the root owner registers, updates, admits or revokes a connector, reviews its snapshots, sets its
tool policies and registers a connection without a sign-in. Another signed-in person gets 409
`owner_only`; they manage and revoke only their own personal connections.

A connector moves through these states:

| State | Meaning |
| --- | --- |
| `draft` | Registered. It can be tested, but not used |
| `active` | The owner admitted it |
| `degraded` | The last test failed at the server. Only reads are allowed; a good test restores it |
| `quarantined` | The server changed what it declares. Nothing is allowed until the owner reviews it |
| `revoked` | Ended for good |

### 1. Register

For a [catalog connector](mcp-connectors.md#verified-catalog), name its key: `slack`, `snowflake`,
`github` or `linear`. The catalog fixes the address, hosts and sign-in method.

```sh
tessera mcp-connectors register --catalog-key slack
```

The shipped catalog entries use reserved example addresses and sign in with OAuth. You can register and
admit them, but not test them yet.

A custom connector needs every option. It must be a Streamable HTTP server at an HTTPS address on port
443. It can use a service connection only, never a personal one.

```sh
tessera mcp-connectors register --slug docs_search --display-name "Docs search" \
  --endpoint-url https://mcp.example.com/mcp --auth-mode none \
  --egress-host mcp.example.com
```

The answer holds the `connector_id`, `revision` and `admission_digest` that the next steps need. These
commands never look a revision or digest up for you: passing it states that you read that exact record.
If the record changed since, the command is refused.

### 2. Test and discover tools

```sh
tessera mcp-connectors test CONNECTOR_ID
```

This does a real handshake and reads the tool list. It calls no tool. Check `ok` in the answer: a server
that did not answer properly gives `"ok": false` with an `error` code, and the command still exits 0.
The tool list is stored as a *snapshot* that waits for review.

### 3. Admit

```sh
tessera mcp-connectors admit CONNECTOR_ID --expected-revision REVISION \
  --expected-admission-digest DIGEST --acknowledge-data-flow
```

`--acknowledge-data-flow` is required. It records that you accept that whatever an agent reads through
this connector goes to that agent's model provider. The digest covers the address, the allowed hosts and
the sign-in method. An admitted connector cannot be edited; to change one, register another.

### 4. Review the tool list

```sh
tessera mcp-connectors snapshots CONNECTOR_ID
tessera mcp-connectors review CONNECTOR_ID SNAPSHOT_ID --decision approve \
  --expected-catalog-sha256 UPSTREAM_CATALOG_SHA256 --reason "Read all tool descriptions"
```

Read the names, descriptions and schemas first. The server's operator wrote them, and an agent will see
them, so treat them as untrusted text.

### 5. Set tool policies

```sh
tessera mcp-connectors show CONNECTOR_ID
tessera mcp-connectors set-policy CONNECTOR_ID --expected-revision REVISION \
  --tool search=read_only --confirm-loosening
```

- Approving a snapshot raises the revision, so read it again with `show`.
- A tool without a policy is not enabled. Each `--tool` is `NAME=EFFECT[,RULE]`; repeat it for several.
  Either all named tools change or none.
- A custom tool starts as `destructive_or_financial`. A change that allows more needs
  `--confirm-loosening`, otherwise it is refused with `tool_policy_loosening`.
- `RULE` is `default` or `relaxed`; `always` is refused with `approval_rule_unsupported`. `relaxed` can lift the approval only where the
  [approval table](mcp-connectors.md#involvement-levels-and-approvals) says so.
- This command cannot lower a generic catalog tool such as Snowflake's `execute_sql`. That needs a
  recorded limit on the credential, which nothing sets yet: `structural_limit_required`.
- A tool refused with `name_conflicts_sealed_policy` needs an alias, which no route sets yet. It stays
  unusable.

### When a server changes

Each test compares the server with the approved snapshot.

| Change | Effect |
| --- | --- |
| A tool was changed or removed, or the server's identity, protocol version, hosts or OAuth details changed | The connector is `quarantined` and the new list waits for review |
| A tool was only added | Nothing is quarantined. The new tool is unusable until you approve the list and set its policy |

To end a quarantine, compare the pending snapshot with the approved one and approve it. A tool that is
gone stays held. If you reject it, the connector stays quarantined. A server that goes back to its old
list also needs a review. Comparing lists reveals a changed description, not changed behaviour.

## Connections and secrets

A connection is one account on the external service: a **service account**, set up by the owner, or a
**personal** (`user_delegated`) one, set up by the person it belongs to. Use a service account for
autonomous work. [Whose permissions an agent uses](mcp-connectors.md#whose-permissions-an-agent-uses)
compares them.

### Register a connection without a sign-in

For a connector whose `auth_mode` is `none` or `static_token`. Only the root owner can do this. A
connector that signs in with OAuth is refused with `mcp_state_conflict`.

```sh
tessera mcp-connectors connect CONNECTOR_ID --principal-kind service_account \
  --account-label "docs-bot"
tessera mcp-connectors confirm-connection CONNECTION_ID --expected-account-label "docs-bot"
```

1. `connect` records the account. The connection is `pending`, and nothing can be granted on it.
2. `confirm-connection` repeats the label exactly, and the connection becomes `active`. Another label is
   refused with `external_account_mismatch`.

- **The label is your own statement.** Nothing at the server is asked, now or later, which account it is.
  For a server without credentials, name what the connection is for.
- **Scopes are a note.** `--granted-scope` (repeatable) records what the account may do at the service.
  It limits nothing in Tessera; the [grant](#grants) does.
- **The connector** must be `active` or `degraded`, both when the connection is registered and when it is
  confirmed; otherwise the answer is `mcp_state_conflict`. At both steps its stored address, allowed hosts
  and approved snapshot are checked again by the rules of registration. A record that breaks them or
  cannot be read is refused with `invalid_record`, and the connection stays `pending`. Repeating a
  confirmation that already succeeded, with the same key, returns the current record without new checks. The broker
  checks the addresses that the name resolves to when it connects.
- **Personal connections** are not made this way in practice. A custom connector has none
  (`user_delegated_unavailable`), and the catalog's connectors sign in with OAuth. The control plane would
  record `user_delegated` as the owner's own, never as someone else's.
- **Screens.** The root owner can also register and confirm these connections in the
  [desktop app and web interface](mcp-connectors-ui.md#register-a-connection-without-a-sign-in). The mobile
  app shows and revokes them, but cannot create or confirm one.

**With a fixed token**, a connector with `--auth-mode static_token` also needs the metadata of a sealed
token: `--secret-version`, `--kek-id`, `--secret-blob-sha256` and, optionally, `--secret-expires-at`.
There is no option for the token itself. Such a connection **is a record only**, for two reasons:

- The broker refuses every request that names a sealed token with `custody_unavailable`.
- A token is sealed for one connection id, and `connect` gives out that id only after it was told the
  digest of the sealed token. So the recorded digest cannot be that of a token sealed for this
  connection. The metadata is stored as given and compared with nothing.

### Sign in with OAuth

This is the intended procedure for catalog connectors. Today the first command answers
`oauth_unavailable`.

```sh
tessera mcp-connectors sign-in CONNECTOR_ID --principal-kind service_account
tessera mcp-connectors connections --connector-id CONNECTOR_ID
tessera mcp-connectors confirm-sign-in FLOW_ID --expected-account-label "ACCOUNT_LABEL"
```

1. `sign-in` prints an `authorization_url`. It works once, within ten minutes, and only in the
   browser that started the sign-in, which holds a cookie for it. A sign-in started on the command line
   therefore cannot be finished in a browser; start it in the web interface or the desktop app.
2. The provider returns the browser to Tessera. The page never says whether the sign-in worked. See
   [the sign-in callback](mcp-connectors.md#the-sign-in-callback) for the address it must reach.
3. `connections` shows the account you reached under `pending_flow`. Confirm only if it is the account
   you meant. Until then nothing is connected, and only the person who started can confirm.

The sign-in uses PKCE. The broker is to keep the verifier and seal the tokens, so neither reaches the
control plane.

### Where secrets are

The control database stores which sealed secret version a connection uses, never the secret. No route
and no `tessera mcp-connectors` command accepts or returns a token. Fixed tokens are sealed on the
broker's host with the [custody command line](secret-custody.md#owner-command-line). A sealed token alone
grants nothing, and the broker does not open sealed tokens yet (`custody_unavailable`).

### Revoke a connection

```sh
tessera mcp-connectors revoke-connection CONNECTION_ID --reason "Account no longer needed"
```

This ends the connection, its grants and its unfinished sign-ins. Read `upstream_revocation` in the
answer: only `succeeded` means that the provider revoked the token. For `failed` or `not_attempted`,
[revoke it at the provider](#respond-to-an-incident) yourself.

## Grants

Without a grant, an agent can use nothing. A grant lets one agent use one connection in one project:

```sh
tessera mcp-connectors grant --project-id PROJECT --agent-principal-id AGENT \
  --connection-id CONNECTION_ID --tool-name mcp_docs_search_search \
  --max-effect-class read_only --max-calls-per-day 50 \
  --expires-at 2027-01-31T00:00:00+00:00
tessera mcp-connectors grants --project-id PROJECT --status active
tessera mcp-connectors revoke-grant GRANT_ID --project-id PROJECT --reason "Task finished"
```

| Term | Rule |
| --- | --- |
| Tools | Either `--tool-name` (repeatable, the name an agent sees) or `--tool-class` (every enabled tool of that effect class, including ones enabled later). Prefer names |
| `--max-effect-class` | The most consequential effect allowed |
| `--max-calls-per-day` | Counted since midnight UTC. Refused calls do not count |
| `--allow-unattended` | Lets a personal connection be used when its person did not start the run. Allowed only with `--max-effect-class read_only`, else `grant_invalid` |
| `--expires-at` | Required, with a UTC offset. At most 30 days ahead for a personal connection |

Terms cannot be edited: create a new grant and revoke the old one. The agent also needs the
`mcp_tools` permission. The grant is checked again at each call, so revoking it stops the next call.

Only the owner grants a service account (`owner_only`), and only its own person a personal connection
(`delegator_mismatch`). The owner can revoke any grant. The [desktop app and web interface](mcp-connectors-ui.md#grants)
offer the same terms; the mobile app can only revoke. After a lost answer, repeat the request with the same
`Idempotency-Key` and an unchanged body, including `expires_at`; a new key would create a second grant.

## How a call is decided

An agent first previews a call, then commits it. Both check the grant, the connector, the tool policy,
the involvement level and the labels of the run. Just before sending, the grant, daily limit, reviewed
tool version and approval are checked once more, in the transaction that records the call.

- **Effect class.** Every tool has [one of four classes](mcp-connectors.md#effect-classes), from
  `read_only` to `destructive_or_financial`. It decides, with the involvement level, whether a person
  must approve.
- **Approval.** An approval covers one exact call: this agent, run, connection, tool version and
  arguments. It works once. A request expires after 24 hours, used or not.
  Listing approvals or connections records lapsed approvals and sign-ins as expired.
- **Taint.** An answer from outside labels the run and its subtasks for good, within one organization and
  project. Later writes, and sometimes reads, then
  [need approval](mcp-connectors.md#after-an-agent-reads-external-content). The run also cannot write to
  the platform's own records, such as proposals and campaigns (`tainted_run`).
- **Repeats.** The same key with the same arguments returns the recorded outcome and sends nothing.
  With other arguments it is refused with `idempotency_key_reused`. A new key cannot repeat a write
  whose outcome is unknown within the same run.

### Decide an approval

```sh
tessera mcp-connectors approvals --project-id PROJECT
tessera mcp-connectors decide APPROVAL_ID --project-id PROJECT --decision approve \
  --expected-args-sha256 ARGS_SHA256 --reason "Checked channel and text"
```

Read `args_preview`, `effect_class` and `taint_labels` before you decide. The preview hides secrets and
the digest covers the full arguments. The request may also appear in the
[owner inbox](owner-inbox.md), but only for the people who can see the approval, and an answer there
approves nothing. Approving does not send the call:
the agent must commit it, and only the audit shows whether it ran.

## How hosted agents use connector tools

The agent service asks the control plane for the tools and for every call. It never contacts the broker
or the external server, and it decides nothing itself:

1. On the agent host, `RemoteExternalMcpTools` (`tessera_agent.external_mcp_client`) lists the tools and
   passes on each preview and commit with the live run's state. It uses the host's own agent credential.
2. In the control plane, `ExternalMcpTools` (`tessera_agent.external_mcp_tools`) receives them through
   the [agent routes](#agent-routes).
3. `McpBrokerAdapter` decides the call, asks for an approval, and sends it through the broker once.
4. `McpConnectorStore` holds the grants, reviewed tools, approvals, run labels and the call ledger.

The tests use a scripted server.

### Turn it on

Both settings are off by default, and neither grants anything.

1. Start the control service with the broker's socket and a file that says which data each agent model
   destination may receive:

   ```sh
   tessera serve --mcp-broker-socket /run/tessera-mcp-broker/broker.sock \
     --mcp-destination-data-classes /etc/tessera/mcp-destinations.json
   ```

   ```json
   {"agents.local": ["public"]}
   ```

   The key is the destination as it was enrolled. The classes are `public`, `private_derived` and
   `private`. Every tool's answers count as `private` unless its policy records another class, so the
   example above refuses most tools; add `private` only if that model provider may receive such data.
   Without the setting, or for a destination that it does not name, every external call is refused with
   `data_class_refused`. A malformed or unsafe file stops the start. The
   [broker page](mcp-broker.md#hosted-agents) has the rules for the file.
2. Add `--external-mcp-tools` to the command of the agent service (`tessera-agents`), and name the
   granted tools in the agent's profile.

**Without the flag** the service attaches no bridge and never asks the agent routes, so its runs are
offered no connector tool.

**If the tools cannot be listed** the agent gets none of them. The log has only a warning code,
`external_tools_unlisted` or `external_tools_malformed`. An agent whose profile names such a tool is
refused with `external_tool_not_granted` and tried again later; any other agent runs without them.

### What still limits use

- **No OAuth.** Sign-in answers `oauth_unavailable`, so no catalog connector can be connected.
- **No stored secrets.** The broker refuses a request that names one (`custody_unavailable`), so it
  reaches only [servers that need no token](mcp-broker.md).
- **Every run counts as unattended,** even one that a person woke, because nothing recorded proves who
  did. A personal connection therefore works only with a grant that has `--allow-unattended`, and only
  for reads.
- **The grant belongs to the host's credential.** Agents that share a host and a project share its
  grants. Each agent's profile lists the tools it may use.

### What an agent is offered

- When the service loads an agent, the bridge mounts the enabled, reviewed tools that a live grant of this agent
  selects in this project, over an active connection. Other tools are not shown.
- If the agent's profile lists an `mcp_` tool without a live grant, the host refuses that toolset with
  `external_tool_not_granted`.
- A tool whose exposed name contains `approve` is held back.
- The model gets the name, a description and the input schema. The description starts with Tessera's own
  warning that answers are untrusted data. The server's text follows, marked as the server's, on one line
  without control characters and cut to 400 characters.
- Descriptions inside the schema are cut to 200 characters; titles, examples and comments go. A schema
  over 4,096 bytes is sent in a shorter notation where possible. The full reviewed schema still checks
  the arguments.
- Every tool, even a read, must be previewed and committed. A direct call answers `preview_required`.

Being offered a tool is not permission: each preview and each commit is decided again.

### What is refused by default

| Situation | Result |
| --- | --- |
| No grant for this agent, project and tool | `no_grant` |
| The grant was revoked or has expired | `grant_revoked`, `grant_expired` |
| A project the agent cannot reach, or one of another organization | `not_found` or `forbidden`. A grant never carries over |
| The tool was approved again in another form after it was mounted | `mcp_digest_mismatch`, until the agent is given the new form |
| The tool no longer matches the approved snapshot, or the server changed | `connector_quarantined` |
| No live run stands behind the call, or it names another run | `tool_unavailable` |
| The run was killed, stopped or paused, or is over budget | `killed`, `run_stopped`, `run_paused`, `budget_exceeded` |
| The agent's model destination is not listed for the result's data class | `data_class_refused`. An [unlisted destination](#turn-it-on) receives nothing |

- **Guards.** The live run and the control records are both read at the decision, and either one can stop
  the call. Live signals that cannot be read count as a pause.
- **Who started the run.** Every run of the agent service counts as unattended, which limits [personal connections](mcp-connectors.md#whose-permissions-an-agent-uses).
- **Secrets.** The bridge neither takes nor returns a token; only the broker process handles them. An
  unexpected error reaches the agent as a fixed sentence, never as its own text.
- **Taint.** The labels are recorded before the agent sees the answer. A subtask starts with its parent's
  labels, and what it reads labels the parent too. A labelled run may not write shared memory
  (`memory_write_tainted`) or use delegated authority (`tainted_run`). If the labels cannot be read
  after a call that may have been sent, the run gets the label `ext_malformed`.
- **Writes to the platform.** A labelled run also cannot write to the platform's own records, such as
  proposals and campaigns (`tainted_run`). It can still write a note, start a subtask, ask the owner a
  question or stop. It can list the recorded findings of stuck campaigns, but not ask for a new scan.

### When a call needs a person

- **The strictest level wins.** The bridge compares the recorded levels with the level the live run
  reports. An unknown level counts as `hands_on`. The
  [approval table](mcp-connectors.md#involvement-levels-and-approvals) then decides.
- **The refusal names the approval.** The agent gets `approval_required` with the `approval_id` and its
  expiry, and nothing is sent. The bridge has no option to skip this. Where the agent may ask the
  [owner inbox](owner-inbox.md), a reminder appears there; the decision is made on
  [the approval itself](#decide-an-approval).
- **After approval,** the same run must preview and commit the same call again.
- **Taint after a preview counts.** The commit decides again. A write that was allowed at preview is
  refused with `approval_required` if the run has read external content since.
- **An uncertain call is not repeated.** If a call may have been sent and has no definite answer, the
  agent gets `tool_call_uncertain`. Asking again with the same key only reads the ledger: it returns the
  recorded result, or says that the call is still running or that its outcome is uncertain. This holds for every idempotency mode.
  See [Handle an unknown outcome](#handle-an-unknown-outcome).
- **A restart during a commit keeps the call open.** The restarted agent service asks again with the same
  key. An answer given before the ledger is read, such as a 403 or `tool_unavailable`, does not say what
  became of the call, so the run waits as `waiting_outcome` and asks again later. Only a recorded result,
  or a refusal that is given only after the ledger was read, closes the call. `tool_not_allowed`,
  `tool_unavailable` and `invalid_request` can also be given before that, so they never close it.

## HTTP API

People use 22 routes; hosted agents use [three others](#agent-routes). The access tiers are:

- **Person:** the owner or an enrolled person.
- **Owner or own:** the owner sees and changes all. Another person reaches only what belongs to their own
  personal connections; the rest answers 404.
- **Owner:** the root owner only. Another person gets 409 `owner_only`, or 403 `forbidden` for the call audit.
- **Public:** no credential.

Agent, worker and service credentials are refused on every route in this table but the public one.

| Route | Access | `tessera mcp-connectors` |
| --- | --- | --- |
| `GET /mcp-connectors` | Person | `list` |
| `GET /mcp-connectors/{connector}` | Person | `show` |
| `POST /mcp-connectors` | Owner | `register` |
| `POST /mcp-connectors/{connector}/admit` | Owner | `admit` |
| `POST /mcp-connectors/{connector}/revoke` | Owner | `revoke` |
| `POST /mcp-connectors/{connector}/test` | Person | `test` |
| `GET /mcp-connectors/{connector}/snapshots` | Person | `snapshots` |
| `POST /mcp-connectors/{connector}/snapshots/{snapshot}/review` | Owner | `review` |
| `PUT /mcp-connectors/{connector}/tool-policy` | Owner | `set-policy` |
| `GET /mcp-connections` | Owner or own | `connections` |
| `POST /mcp-connections` | Owner | `connect` |
| `POST /mcp-connections/{connection}/confirm` | Owner, who also created it | `confirm-connection` |
| `POST /mcp-connections/{connection}/revoke` | Owner or own | `revoke-connection` |
| `POST /mcp-connectors/{connector}/oauth/start` | Person; a service account only by the owner | `sign-in` |
| `POST /mcp-oauth-flows/{flow}/confirm` | The person who started it | `confirm-sign-in` |
| `GET /mcp-oauth/callback` | Public, with a live single-use `state` and the cookie of the browser that started | none |
| `GET /projects/{id}/mcp-grants` | Owner or own | `grants` |
| `POST /projects/{id}/mcp-grants` | Owner; for a personal connection only its person | `grant` |
| `POST /projects/{id}/mcp-grants/{grant}/revoke` | Owner or own | `revoke-grant` |
| `GET /projects/{id}/agent-tool-approvals` | Owner or own | `approvals` |
| `POST /projects/{id}/agent-tool-approvals/{approval}/decide` | Owner; for a personal connection only its person | `decide` |
| `GET /projects/{id}/mcp-calls` | Owner; another person gets 403 `forbidden` | `calls` |

Every `POST` and `PUT` in this table needs an `Idempotency-Key`, and an unknown body field is refused. Connections,
grants, approvals and calls are paged with `offset` and `limit` (1 to 200) and return `next_offset`.

### Agent routes

Only an enrolled agent's credential can use these. A person's is refused with `agent_only`.

| Route | Does |
| --- | --- |
| `GET /projects/{project_id}/agent-external-tools` | Lists the tools that a live grant offers the caller |
| `POST /projects/{project_id}/agent-external-tools/{name}/preview` | Checks one call. Sends nothing, and needs no `Idempotency-Key` |
| `POST /projects/{project_id}/agent-external-tools/{name}/commit` | Makes one call, under an `Idempotency-Key` |

The control plane checks that the caller hosts the named agent and has reported the run's root as that
agent's. It accepts any run reported this way, and a subtask whose id follows from the root's.

The host also sends the run's guards, involvement level and taint labels. They are added to what the
control plane has recorded, and the stricter value counts. They are still the host's word: a dishonest
host could leave out a guard or a label, or name another open root of the same agent. The grant, the
approval rules and the recorded taint of the named root still hold then.

A commit answers `503` with `certainty: unknown` while the first request under its key is still running.
Send it again with the same key.

### Errors

Refusals of a signed-in route have the same shape:

```json
{"detail": "mcp_revision_conflict: the connector changed since it was read.", "code": "mcp_revision_conflict"}
```

Decide on `code`; `detail` is text for people and may change. Two answers have only `detail`: a 422 of an
[agent route](#agent-routes), and the 503 of a control plane that is not ready.

| Status | Codes | What to do |
| --- | --- | --- |
| 400, 422 | `invalid_request` | Correct the request |
| 401 | `unauthorized` | Use a valid credential |
| 403 | `owner_route_denied` | Use a person's credential, not an agent's |
| 403 | `automation_label_not_owner` | Remove the `X-Tessera-Automation` and `X-Tessera-Delegation` headers; only an owner's credential may send them |
| 403 | `agent_only` | Use an enrolled agent's credential on an agent route |
| 403 | `forbidden` | The credential may not do this here; on an agent route, it does not host the named agent |
| 404 | `not_found` | It does not exist, or you may not see it |
| 409 | `mcp_revision_conflict`, `mcp_digest_mismatch` | Read the record again, review it, then retry |
| 409 | `mcp_state_conflict` | The record's state does not allow this; `detail` names the state |
| 409 | `mcp_name_taken` | Choose another short name; a connector keeps its name after it is revoked |
| 409 | `conflict` | The request conflicts with what is recorded, such as an `Idempotency-Key` already used for another request; `detail` says why |
| 409 | `tool_policy_loosening`, `approval_rule_unsupported` | See [tool policies](#5-set-tool-policies) |
| 409 | `oauth_unavailable`, `oauth_flow_invalid`, `external_account_mismatch` | The [sign-in](#sign-in-with-oauth) cannot start, is no longer valid or reached another account |
| 409 | `oauth_redirect_unavailable` | The control plane has no address for the provider's reply. [Configure it](mcp-connectors.md#the-sign-in-callback), then start again |
| 409 | another code | See the [refusal codes](mcp-connectors.md#refusal-codes) |
| 500 | `internal_error` | The outcome is not known; retry with the same key |
| 503 | `store_busy` | Retry shortly with the same key |

The agent routes add these:

| Status | Codes | What to do |
| --- | --- | --- |
| 409 | `invalid_request` | The run's facts, the arguments or the commit's `Idempotency-Key` are missing or malformed |
| 409 | `tool_unavailable` | The run, project or tool could not be checked. It says nothing about an earlier commit under the same key |
| 409 | `broker_unavailable` | No broker is configured, and the ledger has no call under this key |
| 409 | `argument_validation_failed` | Correct the arguments to match the tool's schema |
| 409 | `cursor_unavailable` | Preview without `as_of_cursor`, or with one that this control plane issued |
| 409 | `preview_required`, `preview_expired`, `preview_mismatch`, `preview_stale`, `preview_used` | Preview the call again, then commit the new digest |
| 409 | `approval_already_used`, `approval_mismatch` | The approval was used up or is for a different call; nothing was sent. Preview the call again, which asks for a new approval if one is needed |
| 409 | `tool_call_uncertain` | The first request sent the call and its outcome is unknown: [check it at the external service](#handle-an-unknown-outcome). Under a new key: the run's same write is still in progress under another key |
| 503 | `commit_in_progress`, `tool_call_uncertain` | The outcome is not known (`certainty: unknown`). Send the commit again with the same key; this never sends the call twice. If the answer stays `tool_call_uncertain`, [handle it as an unknown outcome](#handle-an-unknown-outcome) |

The callback is the exception: it always answers with the same page.

Some 200 answers carry a code too. The `error` of a connector test and the `result.error.code` of a commit
are [broker codes](mcp-broker.md#refusal-codes) or `broker_unavailable`. A test can also give
`broker_answer_lost` (no readable answer from the broker), and a commit `tool_reported_error` (the tool
itself reported an error).
In the agent's tool list, `refused` gives a `manifest_` code for each connector whose tools cannot be offered.

The command line prints one JSON document. It exits 0 for success, 1 for a refusal and 2 for wrong
arguments. A refusal is printed as `{"status": ..., "body": {"detail": ..., "code": ...}}`. A write
prints its `idempotency-key` to standard error; pass it back with `--idempotency-key` only to retry the
identical command, for example after a lost answer.

## Audit external calls

```sh
tessera mcp-connectors calls --project-id PROJECT --limit 200
tessera mcp-connectors calls --project-id PROJECT --outcome outcome_unknown
```

Only the root owner can read this audit, because it covers everyone in the project. An enrolled person gets
403 `forbidden`, also when they filter for their own calls.

These records are also events in the project labbook (`GET /projects/{id}/labbook`), in the agent notebook and
in the notebook part of a study or experiment export. There, only the root owner sees every MCP event. An
enrolled person sees the grants they gave and the approvals that only they can decide, and no calls. An agent
sees no MCP events. This does not change which other project events they see.

The same rule covers the [owner inbox](owner-inbox.md#requests-about-mcp-calls) request that points to an
approval, and its `owner_decision.*` events: the root owner sees them all, and an enrolled person only those
for approvals that only they can decide. Run logs and reports that an agent writes are not part of this audit:
people in the project can read them, and they can name the tools a run used.

Filter with `--agent-id`, `--person-id`, `--connector-id` and `--outcome`. Each entry names the agent,
run, person, connection, grant, approval, tool and host. Arguments and results appear only as digests.

| Outcome | Meaning |
| --- | --- |
| `intent` | Recorded before sending, with no result yet. If it stays, treat it as unknown |
| `succeeded` | The server answered without an error |
| `failed_definite` | The server reported an error, or nothing was sent |
| `outcome_unknown` | The call may have taken effect |
| `refused` | Not sent; `refusal_code` says why |

A few refusals have no ledger entry, such as a missing `mcp_tools` permission. They are in the operator
audit: `tessera owner audit`.

## Handle an unknown outcome

A timeout or dropped connection after sending leaves the outcome unknown. The agent is told
`tool_call_uncertain`, and Tessera never sends that call again by itself.

1. List such calls with `--outcome outcome_unknown`. Note the tool, `started_at` and host.
2. Check at the external service whether the change happened.
3. If it did, there is nothing to repeat. If it did not, make the change yourself, or let a new run
   make it.

**Limit.** The [rules](mcp-connectors.md#when-the-outcome-of-a-call-is-unknown) let the owner mark a call
done or failed or allow a retry, but no route or command does this yet. The entry stays
`outcome_unknown`, and the same run cannot repeat that call.

## Respond to an incident

Stop at the narrowest level that surely covers the problem:

| Problem | Command | Ends |
| --- | --- | --- |
| One agent misbehaves with one connection | `tessera mcp-connectors revoke-grant` | That grant |
| A token or account may be exposed | `tessera mcp-connectors revoke-connection` | The connection and its grants |
| The server cannot be trusted | `tessera mcp-connectors revoke` | The connector, its connections and their grants, for good |
| You do not know which agent | `tessera owner agent-loop kill` | Every agent run of the project, until cleared |

```sh
tessera mcp-connectors show CONNECTOR_ID
tessera mcp-connectors revoke CONNECTOR_ID --expected-revision REVISION \
  --reason "Suspected compromise"
```

Then:

1. **Revoke the token at the provider**, unless `upstream_revocation` is `succeeded`. The broker cannot
   revoke tokens yet. Destroy a sealed fixed token with the
   [custody command line](secret-custody.md#owner-command-line).
2. **Read the audit** for the connector: `calls --project-id PROJECT --connector-id CONNECTOR_ID`, in
   each project that had a grant. Include `intent` and `outcome_unknown`.
3. **Check the external service's own log.** Tessera records only calls made through it. A call that was
   already sent is not undone by a revocation.
4. **To resume,** register a new connector. A revoked one cannot be restored, and its short name stays
   taken. A catalog connector's name is fixed, so revoking it prevents registering it again; prefer
   revoking its connection if the server itself is sound.
