# Third-party MCP connector hub

The hub is the part of the control plane that registers MCP servers run by others, records who may
use them, and audits each call. This page is the procedure for operators and the reference for
developers who call its API.

| Page | Covers |
| --- | --- |
| This page | Commands, routes, errors, audit and incident steps |
| [MCP connectors](mcp-connectors.md) | The rules: whose permissions apply, the approval table, taint, the catalog and every refusal code |
| [Outbound MCP broker](mcp-broker.md) | The separate process that contacts the servers, and its deployment |
| [Secret custody](secret-custody.md) | How tokens are sealed on the broker's host |

## What works today

| Step | State |
| --- | --- |
| Register, admit, revoke | Works |
| Test, discover tools, review a tool list, set tool policies | Works for a server that needs no credential, with the broker running |
| OAuth sign-in | The routes exist. The broker cannot start a sign-in yet, so they answer `oauth_unavailable` |
| A connection with a fixed token, or with no credential | No route or command creates one yet |
| Grants and approvals | The routes exist, but need a connection first |
| Calls by agents | The decision, approval and call code is tested, but no agent run is offered these tools |
| Settling an unknown outcome | Not available: no route or command does it |

So you can review connectors now, but **no agent can use one yet**. Sections below that depend on a
missing step say so.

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

A connector moves through these states:

| State | Meaning |
| --- | --- |
| `draft` | Registered. It can be tested, but not used |
| `active` | A person admitted it |
| `degraded` | The last test failed at the server. Only reads are allowed; a good test restores it |
| `quarantined` | The server changed what it declares. Nothing is allowed until a person reviews it |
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
- `RULE` is `default` or `relaxed`. `relaxed` can lift the approval only where the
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

### Sign in with OAuth

This is the intended procedure for catalog connectors. Today the first command answers
`oauth_unavailable`.

```sh
tessera mcp-connectors sign-in CONNECTOR_ID --principal-kind service_account
tessera mcp-connectors connections --connector-id CONNECTOR_ID
tessera mcp-connectors confirm-sign-in FLOW_ID --expected-account-label "ACCOUNT_LABEL"
```

1. `sign-in` prints an `authorization_url`. Open it yourself, within ten minutes. It works once, so do
   not share it.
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

## How a call is decided

An agent first previews a call, then commits it. Both check the grant, the connector, the tool policy,
the involvement level and the labels of the run. Just before sending, the grant, daily limit, reviewed
tool version and approval are checked once more, in the transaction that records the call.

- **Effect class.** Every tool has [one of four classes](mcp-connectors.md#effect-classes), from
  `read_only` to `destructive_or_financial`. It decides, with the involvement level, whether a person
  must approve.
- **Approval.** An approval covers one exact call: this agent, run, connection, tool version and
  arguments. It works once. A request expires after 24 hours, used or not.
- **Taint.** An answer from outside labels the run and its subtasks for good. Later writes, and sometimes
  reads, then [need approval](mcp-connectors.md#after-an-agent-reads-external-content).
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
[owner inbox](owner-inbox.md), but an answer there approves nothing. Approving does not send the call:
the agent must commit it, and only the audit shows whether it ran.

## HTTP API

There are 20 routes. The access tiers are:

- **Person:** the owner or an enrolled person.
- **Owner or own:** the owner sees and changes all. Another person reaches only what belongs to their own
  personal connections; the rest answers 404.
- **Public:** no credential.

Agent, worker and service credentials are refused on every route but the public one.

| Route | Access | `tessera mcp-connectors` |
| --- | --- | --- |
| `GET /mcp-connectors` | Person | `list` |
| `GET /mcp-connectors/{connector}` | Person | `show` |
| `POST /mcp-connectors` | Person | `register` |
| `POST /mcp-connectors/{connector}/admit` | Person | `admit` |
| `POST /mcp-connectors/{connector}/revoke` | Person | `revoke` |
| `POST /mcp-connectors/{connector}/test` | Person | `test` |
| `GET /mcp-connectors/{connector}/snapshots` | Person | `snapshots` |
| `POST /mcp-connectors/{connector}/snapshots/{snapshot}/review` | Person | `review` |
| `PUT /mcp-connectors/{connector}/tool-policy` | Person | `set-policy` |
| `GET /mcp-connections` | Owner or own | `connections` |
| `POST /mcp-connections/{connection}/revoke` | Owner or own | `revoke-connection` |
| `POST /mcp-connectors/{connector}/oauth/start` | Person; a service account only by the owner | `sign-in` |
| `POST /mcp-oauth-flows/{flow}/confirm` | The person who started it | `confirm-sign-in` |
| `GET /mcp-oauth/callback` | Public, with a live single-use `state` | none |
| `GET /projects/{id}/mcp-grants` | Owner or own | `grants` |
| `POST /projects/{id}/mcp-grants` | Owner; for a personal connection only its person | `grant` |
| `POST /projects/{id}/mcp-grants/{grant}/revoke` | Owner or own | `revoke-grant` |
| `GET /projects/{id}/agent-tool-approvals` | Owner or own | `approvals` |
| `POST /projects/{id}/agent-tool-approvals/{approval}/decide` | Owner; for a personal connection only its person | `decide` |
| `GET /projects/{id}/mcp-calls` | Person | `calls` |

Every `POST` and `PUT` needs an `Idempotency-Key`, and an unknown body field is refused. Connections,
grants, approvals and calls are paged with `offset` and `limit` (1 to 200) and return `next_offset`.

### Errors

Every refusal of a signed-in route has the same shape:

```json
{"detail": "mcp_revision_conflict: the connector changed since it was read.", "code": "mcp_revision_conflict"}
```

Decide on `code`; `detail` is text for people and may change.

| Status | Codes | What to do |
| --- | --- | --- |
| 400, 422 | `invalid_request` | Correct the request |
| 401 | `unauthorized` | Use a valid credential |
| 403 | `owner_route_denied` | Use a person's credential, not an agent's |
| 404 | `not_found` | It does not exist, or you may not see it |
| 409 | `mcp_revision_conflict`, `mcp_digest_mismatch` | Read the record again, review it, then retry |
| 409 | `mcp_state_conflict` | The record's state does not allow this; `detail` names the state |
| 409 | `mcp_name_taken` | Choose another short name; a connector keeps its name after it is revoked |
| 409 | another code | See the [refusal codes](mcp-connectors.md#refusal-codes) |

The callback is the exception: it always answers with the same page.

The command line prints one JSON document. It exits 0 for success, 1 for a refusal and 2 for wrong
arguments. A refusal is printed as `{"status": ..., "body": {"detail": ..., "code": ...}}`. A write
prints its `idempotency-key` to standard error; pass it back with `--idempotency-key` only to retry the
identical command, for example after a lost answer.

## Audit external calls

```sh
tessera mcp-connectors calls --project-id PROJECT --limit 200
tessera mcp-connectors calls --project-id PROJECT --outcome outcome_unknown
```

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
