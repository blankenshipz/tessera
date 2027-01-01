# Connecting an external MCP tool safely with scoped grants

Register a third-party MCP server, inspect what it offers, admit it, and set strict tool policies, while
every agent stays locked out.

> **What works.** **Part 1** reviews a server that needs no credential and gives nobody access. **Part 2**
> is reference for connecting and granting it. Servers that need a token or an OAuth sign-in cannot be
> used yet. For access to Tessera itself, use
> [the alternative below](#an-alternative-that-works-today).

## Two different things called MCP

| | Tessera's own MCP server | Third-party MCP connector |
|---|---|---|
| Direction | Your agent calls **Tessera** | Tessera's agents call **someone else's server** |
| Program | `tessera-mcp`, started by your MCP client | the connector hub and its broker |
| Access comes from | an enrolled credential: one project, one destination, listed scopes | a grant: one agent, one connection, named tools |
| State | **Works** | Works for servers that need no credential |
| Guide | [API and MCP quickstart](api-mcp-quickstart.md#connect-an-mcp-client) | this page and the [hub guide](mcp-connector-hub.md) |

## Prerequisites

- Tessera running from a source checkout, with a project: [the first five minutes](quickstart.md#your-first-five-minutes).
- A Streamable HTTP MCP server at an HTTPS address on port 443 that **needs no credential** and that you
  are allowed to use. Its host must resolve to a public address.
- About 15 minutes, plus the time to read the tool list. That reading is the real safety step.

Run everything from the checkout. Replace the placeholders, and set these in each terminal:

```sh
export OWNER="$PWD/.tessera/owner.header"
export PROJECT="PROJECT_ID"
export MCP_HOST="mcp.example.com"
export BROKER="$HOME/.tessera-mcp"
hub() { uv run --locked tessera mcp-connectors "$@" --owner-header "$OWNER"; }
```

`hub` only shortens the commands below. Each prints JSON, and exits 1 when it is refused.

# Part 1: works today

## 1. Start the egress proxy and the broker

Only the broker contacts the external server, and only through a proxy that allows the hosts you list. For
a trial, run both as yourself. For a permanent setup use the
[systemd units](mcp-broker.md#deploy-with-systemd), which isolate them from each other and from control.

```sh
mkdir -p "$BROKER" && chmod 700 "$BROKER"
cat > "$BROKER/allowlist.json" <<EOF_ALLOW
{"destinations": [{"host": "$MCP_HOST", "port": 443}], "max_egress_bytes": 104857600}
EOF_ALLOW
uv run --locked python -m tessera_worker.egress_proxy --config "$BROKER/allowlist.json" \
  --journal "$BROKER/egress.jsonl" --listen 127.0.0.1:8118
```

Always give `--listen`: the default listens on every network interface. In a second terminal:

```sh
uv run --locked python -m tessera_mcp_broker serve --socket "$BROKER/broker.sock" \
  --proxy-url http://127.0.0.1:8118
```

Stop your control service with Ctrl-C and start it again with the socket:

```sh
uv run --locked tessera serve --state-dir .tessera --port 8765 \
  --mcp-broker-socket "$BROKER/broker.sock"
```

Control and the broker must run as the same user here, because the socket is private to its owner.

## 2. Register the server

```sh
hub register --slug docs_search --display-name "Docs search" \
  --endpoint-url "https://$MCP_HOST/mcp" --auth-mode none --egress-host "$MCP_HOST"
```

Expect `"state": "draft"`. Note `connector_id`, `revision` and `admission_digest`. The host is now on two
lists, the connector's and the proxy's, and both must allow it. Choose the slug with care: it stays taken
even after you revoke the connector.

The catalog entries (`slack`, `snowflake`, `github`, `linear`) can be registered and admitted, but not
tested: they use example addresses and need a sign-in.

## 3. Test it and discover its tools

```sh
hub test CONNECTOR_ID
hub snapshots CONNECTOR_ID
```

`test` makes a real handshake and reads the tool list. It calls no tool. **Check `"ok": true`:** a failed
test also exits 0, with an `error` code. The tool list is stored as a snapshot that waits for review.

Read every name, description and input schema. The server's operator wrote them and an agent's model
would read them, so treat them as untrusted text. Reject the list if a description gives instructions to
the reader, or if a tool does more than you need.

## 4. Admit the connector

```sh
hub show CONNECTOR_ID
hub admit CONNECTOR_ID --expected-revision REVISION \
  --expected-admission-digest ADMISSION_DIGEST --acknowledge-data-flow
```

Check the endpoint, hosts and sign-in method in `show`, and copy the revision and digest from there. The
last option records that you accept that whatever an agent reads through this connector goes to its model
provider. Expect `"state": "active"`. An admitted connector cannot be edited; register another instead.

## 5. Approve the tool list

```sh
hub review CONNECTOR_ID SNAPSHOT_ID --decision approve \
  --expected-catalog-sha256 UPSTREAM_CATALOG_SHA256 --reason "Read all tool descriptions"
```

Both values come from `hub snapshots`. This pins exact names, descriptions and schemas. If a later test
finds one changed or removed, the connector is `quarantined` until the owner reviews it. A changed
**behaviour** behind the same description is not detected.

## 6. Set the narrowest tool policy

Approving raised the revision, so read it again:

```sh
hub show CONNECTOR_ID
hub set-policy CONNECTOR_ID --expected-revision REVISION \
  --tool search=read_only --confirm-loosening
```

- Replace `search` with a tool name from the snapshot. Name only the tools you need: a tool without a
  policy is not enabled.
- A custom tool starts in the strictest class, `destructive_or_financial`, so `read_only` is a loosening
  and needs the confirmation. Use it only if the tool really cannot change anything. The server's own
  description is not proof.
- Leave the approval rule at `default`; do not use `relaxed` for a new server. See
  [effect classes](mcp-connectors.md#effect-classes).

On desktop and web, steps 2 to 6 are under **MCP Connectors** in the **Server** group. The mobile app can
only show the result: open **More**, then **Administration**, then **MCP connectors**. It cannot register,
test, admit, review or set a policy ([what each client can do](mcp-connectors-ui.md#what-the-mobile-app-can-do)).

## 7. Verify that access is denied by default

An active connector with an approved tool still gives nobody access. All three lists should be empty:

```sh
hub connections --connector-id CONNECTOR_ID
hub grants --project-id "$PROJECT" --status active
hub calls --project-id "$PROJECT" --connector-id CONNECTOR_ID
```

An agent cannot open this door itself: agent, worker and service credentials are refused on every hub
route. If you have an enrolled agent, try its credential. A private header file keeps the token out of the
process list:

```sh
AGENT_HEADER="$(mktemp)"
{ printf 'Authorization: Bearer '; cat AGENT_TOKEN_FILE; } > "$AGENT_HEADER"
curl -sS -w '\n%{http_code}\n' -H @"$AGENT_HEADER" \
  -H 'X-Agent-Destination: AGENT_DESTINATION' http://127.0.0.1:8765/mcp-connectors
rm "$AGENT_HEADER"
```

Expect 403 with `owner_route_denied`.

## 8. Revoke and clean up

To end the connector for good, read its current revision and revoke it:

```sh
hub show CONNECTOR_ID
hub revoke CONNECTOR_ID --expected-revision REVISION --reason "Trial finished"
```

Expect `"state": "revoked"`. This cannot be undone, and the record stays for audit. Then stop the broker
and the proxy, start control without `--mcp-broker-socket`, and delete `$BROKER`. Keep
`egress.jsonl` first if you want the proxy's record of the hosts contacted.

# Part 2: reference for connecting and granting

These steps come between 6 and 8 and give an agent access. They also need the hosted-agent settings in
[turn it on](mcp-connector-hub.md#turn-it-on). Read the
[connection procedure](mcp-connector-hub.md#register-a-connection-without-a-sign-in) first.

| Step | Command | What happens today |
|---|---|---|
| Connect an account by OAuth | `hub sign-in CONNECTOR_ID --principal-kind service_account` | An admitted catalog connector: refused with `oauth_unavailable`. A draft, or the `--auth-mode none` connector of step 2: refused with `mcp_state_conflict` |
| Connect a server that needs no credential | `hub connect CONNECTOR_ID --principal-kind service_account --account-label LABEL`, then `hub confirm-connection CONNECTION_ID --expected-account-label LABEL` | Works: `pending`, then `active` |
| Connect a fixed token | `hub connect` with the sealed token's metadata | Recorded only; the broker answers `custody_unavailable` |
| Grant one agent access | `hub grant ...` | Works on an `active` connection |
| Approve or deny one call | `hub approvals`, `hub decide` | Works |
| Audit calls | `hub calls` | Works |
| Settle an unknown outcome | none | Not available |

On desktop and web, the root owner can do the second and third rows under **Connections**
([steps](mcp-connectors-ui.md#register-a-connection-without-a-sign-in)). The mobile app cannot.

These rules matter:

- **Credentials.** Prefer a service account with narrow scopes at the provider. Never put a token in a
  prompt, an agent profile, a command-line argument or a form. Tokens belong in
  [secret custody](secret-custody.md) on the broker's host.
- **Minimal grant.** One agent, one project, exact tool names, `read_only`, a low daily limit and a short
  expiry. The shape is:

  ```text
  hub grant --project-id PROJECT --agent-principal-id AGENT --connection-id CONNECTION_ID \
    --tool-name mcp_docs_search_search --max-effect-class read_only \
    --max-calls-per-day 20 --expires-at 2027-01-31T00:00:00+00:00
  ```

- **Approvals.** An approval covers one exact call, once. Read `args_preview`, `effect_class` and
  `taint_labels` first. An answer in the [owner inbox](owner-inbox.md) approves no tool call.
- **Revoking.** Stop at the narrowest level that covers the problem: the grant, then the connection, then
  the connector. Also revoke the token at the provider unless `upstream_revocation` is `succeeded`. See
  [respond to an incident](mcp-connector-hub.md#respond-to-an-incident).

## An alternative that works today

If you want an agent you already use, in your own MCP client, to work with **Tessera** under scoped
access, enroll it for Tessera's own MCP server. This does not reach third-party tools. Any other MCP server
that you add to that client is outside Tessera's grants, approvals and audit.

1. **Enroll it** for one project. Without `--allow-...` options it can only read:

   ```sh
   uv run --locked python scripts/enroll_local_mcp.py --owner-header "$OWNER" \
     --private-dir "$HOME/tessera-mcp-agent" --project-id "$PROJECT" \
     --destination planner.local --duration-minutes 60
   ```

2. **Check the credential, its scopes and the server:**

   ```sh
   uv run --locked tessera api check --mcp --token-file "$HOME/tessera-mcp-agent/agent-token" \
     --project-id "$PROJECT" --destination planner.local
   ```

3. **Add `tessera-mcp` to your client** with the
   [configuration example](api-mcp-quickstart.md#connect-an-mcp-client). Give it the path of the token
   file, never `owner.header`.
4. **Verify the denial.** Repeat the request of [step 7](#7-verify-that-access-is-denied-by-default) with
   this token file and `planner.local`, and expect 403.
5. **Revoke it** when you are done. `CREDENTIAL_ID` is in the answer of step 1:

   ```sh
   curl -sS -X POST -H @"$OWNER" -H "Idempotency-Key: revoke-planner-1" \
     http://127.0.0.1:8765/credentials/CREDENTIAL_ID/revoke
   ```

## Troubleshooting

| You see | Do this |
|---|---|
| `broker_unavailable` | Start the broker, and check that control has the same socket path and user |
| `"ok": false` from `test` | Read `error`. Check the address, that the host is on both lists, and that the server needs no credential. Restart the proxy after you change its list |
| `mcp_revision_conflict`, `mcp_digest_mismatch` | The record changed. Read it again with `show`, review it, then retry |
| `tool_policy_loosening` | The change allows more. Add `--confirm-loosening` only if you mean it |
| `mcp_name_taken` | Choose another slug |
| `quarantined` | Compare the new snapshot with the approved one, then approve or reject it |
| `degraded` | The last test failed at the server. Test again when it is back |
| `oauth_unavailable`, `custody_unavailable` | Expected for now: see [Part 2](#part-2-reference-for-connecting-and-granting) |

All codes: [refusal codes](mcp-connectors.md#refusal-codes).

## Limits

- Admission and pinning record what a person reviewed. They do not show that a server is safe or honest.
- The trial setup runs control, broker and proxy as one user, without the isolation of the systemd units.
- Tessera's audit covers only calls made through Tessera.

**Next:** [run your first agent with owner inbox guardrails](first-agent-with-owner-inbox.md), or read the
[connector rules](mcp-connectors.md).
