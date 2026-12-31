# Connect AI coding agents and pipelines over MCP and HTTP

How to give an agent or a CI job its own narrow credential, let it read what you disclosed and propose
work, and keep the decision with a person.

> **Status.** Developer alpha. The control API and the `tessera-mcp` stdio server work with a local
> service, and the flow below needs no worker, provider or model. A proposal is not an approval, and an
> approval is not proof that anything ran.

## Who this is for

- Developers who use an AI coding agent that speaks MCP and want it to work with Tessera records.
- Teams with a CI job or script that should propose work, or read results, without an owner's
  credential.
- Anyone who writes a client and needs to know what to do after a refusal or a lost reply.

If you want Tessera to run the agent, read
[autonomous research agents](autonomous-research-agents.md) instead. For every flag of the connection
checks, see the [API and MCP quickstart](../api-mcp-quickstart.md).

## How it fits together

```text
AI coding agent --stdio--> tessera-mcp --+
CI job or script ------------------------+--HTTP(S)--> control API --> records
Person, with a separate credential ------+
```

The control API checks an agent's credential, destination, project and scope on every call. MCP adds
typed tools and worded errors. It adds no authority. Use MCP when a model chooses the calls, and HTTP
when your code does. `tessera-mcp` is a stdio server that your client starts as a child process. There
is no hosted MCP endpoint to point a client at.

## 5-minute quickstart

You need a trusted checkout, `uv`, `curl` and a POSIX shell. Run the blocks in order, in one shell. All
state goes in a new private directory.

### 1. Start a control service

```sh
uv sync --locked --extra mcp
. .venv/bin/activate
umask 077
export COOKBOOK="$(mktemp -d)"
export TESSERA_CONTROL_URL=http://127.0.0.1:8765
tessera init --state-dir "$COOKBOOK/state"
tessera serve --state-dir "$COOKBOOK/state" --port 8765 > "$COOKBOOK/serve.log" 2>&1 &
```

Wait until `curl http://127.0.0.1:8765/health/ready` answers, then define three helpers: one call as the
owner, one as the agent, and one that reads a field from a saved reply. Credentials reach `curl` from
private files, not from its arguments.

```sh
owner() { curl -sS --fail-with-body -H @"$COOKBOOK/state/owner.header" \
  -H 'Content-Type: application/json' "$@"; }
agent() { curl -sS --fail-with-body -H @"$COOKBOOK/agent.header" \
  -H 'Content-Type: application/json' "$@"; }
field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
  "$COOKBOOK/$1" "$2"; }
owner "$TESSERA_CONTROL_URL/me"
```

If the last command answers 401, port 8765 was already in use and another service answered. Stop here and
choose another port.

### 2. Create a project

```sh
owner -H 'Idempotency-Key: cookbook-project' -d '{"name":"Integration cookbook"}' \
  -o "$COOKBOOK/project.json" "$TESSERA_CONTROL_URL/projects"
export TESSERA_PROJECT_ID="$(field project.json id)"
```

### 3. Issue a scoped credential

You create the token, and the control API stores its hash.

```sh
export TESSERA_AGENT_TOKEN_FILE="$COOKBOOK/agent.token"
export TESSERA_AGENT_DESTINATION=ci.local
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$TESSERA_AGENT_TOKEN_FILE"
{ printf 'Authorization: Bearer %s\n' "$(cat "$TESSERA_AGENT_TOKEN_FILE")"
  printf 'X-Agent-Destination: %s\n' "$TESSERA_AGENT_DESTINATION"
} > "$COOKBOOK/agent.header"

python3 - <<'PY' | owner -H 'Idempotency-Key: cookbook-agent-1' --data-binary @- \
  -o "$COOKBOOK/credential.json" "$TESSERA_CONTROL_URL/credentials"
import json, os
from datetime import UTC, datetime, timedelta

print(json.dumps({
    "token": open(os.environ["TESSERA_AGENT_TOKEN_FILE"]).read().strip(),
    "kind": "agent", "audience": "control",
    "project_id": os.environ["TESSERA_PROJECT_ID"],
    "expires_at": (datetime.now(UTC) + timedelta(hours=12)).isoformat(),
    "external_agent": {
        "destination": os.environ["TESSERA_AGENT_DESTINATION"],
        "actions": ["context:read", "proposal:create", "proposal:read"],
    },
}))
PY
```

`actions` are the scopes. `expires_at` must be within the next 24 hours. The reply holds the credential's
id and expiry, not the token.

### 4. Check the connection

```sh
tessera api check --mcp
```

It reads the four `TESSERA_*` variables you exported. `PASS auth.credential` should name your three
scopes. `WARN mcp.live.optional` is expected: it lists tools this credential or server does not offer.
The check is read-only and calls no MCP tool.

## Connect your agent

Many MCP clients take an entry like this one; check your client's documentation for its exact format.
Replace the placeholders with absolute paths and your own project id:

```json
{
  "mcpServers": {
    "tessera": {
      "command": "/absolute/path/to/checkout/.venv/bin/tessera-mcp",
      "env": {
        "TESSERA_CONTROL_URL": "http://127.0.0.1:8765",
        "TESSERA_AGENT_TOKEN_FILE": "/private/path/agent.token",
        "TESSERA_PROJECT_ID": "PROJECT_ID",
        "TESSERA_AGENT_DESTINATION": "ci.local"
      }
    }
  }
}
```

Give the **path** of the token file, never the token. The file must be a regular file that you own, with
mode 0600. A control service on another host needs `https://`; for a private certificate, add
`TESSERA_CONTROL_CA_FILE`.

As a first request, ask the agent to call `tessera_status` and tell you its project, scopes and expiry.

## Discover tools from the manifest

The manifest describes the tools without a server, credential or network:

```sh
tessera mcp manifest --agent-view --out "$COOKBOOK/tools.json"
```

This prints the tools for the two proposal scopes:

```sh
python3 - "$COOKBOOK/tools.json" <<'PY'
import json, sys

for tool in json.load(open(sys.argv[1]))["tools"]:
    if tool["available"] and tool["mcp_scope"] in {"proposal:create", "proposal:read"}:
        print(tool["name"], tool["mcp_scope"], tool["permission"], tool["method"], tool["path"])
PY
```

| Field | Use it to |
|---|---|
| `mcp_input_schema` | Build and check arguments. Unknown argument names are refused. |
| `mcp_scope` | Decide which scopes to ask for. It is null where no single enrolled scope applies. |
| `permission` | Tell `read`, `propose`, `decide_delegated` and `owner` apart |
| `method`, `path`, `idempotency_key_required` | Call the same route over HTTP, with a stored key where needed |
| `refusal_codes` | Handle documented refusals by code, not by prose |
| `available` | Skip tools that no agent's server lists |

Three lists are easy to confuse:

- **The manifest** is what this release can offer, including tools for a person's own server.
- **`tools/list`** is what your server registered. Some tools are always listed; others, such as the
  campaign tools, appear only if the credential had the scope when the server started.
- **The scopes** decide what works. A listed tool can still answer 403.

## Scenario: a pipeline proposes, a person decides

A nightly job finds that a smoke test should be repeated. It may describe the task, but a person decides
whether the task enters the project. Meanwhile, a coding agent uses the same credential over MCP to
propose and to read the outcome.

### 1. A person discloses context

An agent sees no project content by default. The owner names the credential and destination that may read
each context:

```sh
owner -H 'Idempotency-Key: cookbook-context-1' --data-binary @- \
  "$TESSERA_CONTROL_URL/projects/$TESSERA_PROJECT_ID/agent-contexts" <<JSON
{"credential_id": "$(field credential.json credential_id)",
 "destination": "$TESSERA_AGENT_DESTINATION",
 "title": "Nightly smoke task", "body": "Propose one smoke task. Do not run it.",
 "classification": "public", "disclosure_approved": true}
JSON
```

### 2. The pipeline reads

```sh
agent "$TESSERA_CONTROL_URL/external-agent/status"
agent "$TESSERA_CONTROL_URL/projects/$TESSERA_PROJECT_ID/agent-contexts"
```

### 3. The pipeline proposes

The snapshot digest here is a placeholder of 64 zeros. Use a real input digest for work you mean to run.

```sh
cat > "$COOKBOOK/proposal.json" <<'JSON'
{
  "proposal_type": "task_plan",
  "plan": {
    "title": "Nightly smoke task", "purpose": "Repeat the smoke test on the current inputs",
    "budget_cents": 0, "max_duration_seconds": 30,
    "execution_spec": {
      "argv": ["python", "-c", "print('smoke')"],
      "input_snapshot_digest": "0000000000000000000000000000000000000000000000000000000000000000",
      "pinned_skill_digests": [], "output_paths": [], "profile": "local-cpu",
      "network_enabled": false, "max_output_bytes": 1024
    }
  },
  "provenance": {"client": "ci-pipeline", "model": "none", "session_id": "build-1"}
}
JSON
agent -H 'Idempotency-Key: build-1-smoke' --data-binary @"$COOKBOOK/proposal.json" \
  -o "$COOKBOOK/proposed.json" "$TESSERA_CONTROL_URL/projects/$TESSERA_PROJECT_ID/agent-proposals"
```

The reply is a 201 with an `id`, a `digest`, `"authority_effect": "none"` and `"promotion": null`. Run the
last command again: you get the same proposal, not a second one. Change the body but keep the key, and the
reply is a 409. `provenance` is what the caller says about itself; Tessera does not verify it.

### 4. An agent does the same over MCP

Your agent would choose these calls itself. This client makes them without a model, which also makes it a
useful smoke test of your setup:

```sh
cat > "$COOKBOOK/client.py" <<'PY'
import asyncio, json, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main(proposal_file):
    body = json.load(open(proposal_file))
    source = body["provenance"]
    proposal = {**body["plan"], "client_name": source["client"], "model": source["model"],
                "session_id": "mcp-1", "idempotency_key": "mcp-1-smoke"}
    server = StdioServerParameters(
        command="tessera-mcp",
        env={k: v for k, v in os.environ.items() if k.startswith("TESSERA_")})
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print(len((await session.list_tools()).tools), "tools")
            for name, arguments in (("tessera_status", {}),
                                    ("tessera_propose_task_plan", proposal),
                                    ("tessera_list_proposals", {"limit": 10})):
                result = await session.call_tool(name, arguments)
                print(name, json.dumps(result.structuredContent, indent=2))

asyncio.run(main(sys.argv[1]))
PY
python "$COOKBOOK/client.py" "$COOKBOOK/proposal.json"
```

The tool takes the plan's fields as separate arguments, and the idempotency key is one of them.

### 5. A person decides

Promotion names the exact digest that the person read. The first call below, with the agent's
credential, is refused with a 403. The second, with the owner's, is a 201:

```sh
PROPOSAL="$TESSERA_CONTROL_URL/agent-proposals/$(field proposed.json id)"
BODY="{\"expected_revision\": 1, \"expected_digest\": \"$(field proposed.json digest)\"}"
agent -H 'Idempotency-Key: promote-1' -d "$BODY" "$PROPOSAL/promote"
owner -H 'Idempotency-Key: promote-1' -d "$BODY" "$PROPOSAL/promote"
agent "$PROPOSAL"
```

The proposal now shows `promotion` with a `task_id`. The task is a **draft** with
`"execution_granted": false`. Nothing has run. The
[local API workflow](../local-api-workflow.md) lists the separate approvals that execution needs.

### 6. Revoke and clean up

```sh
owner -X POST -H 'Idempotency-Key: cookbook-revoke-1' \
  "$TESSERA_CONTROL_URL/credentials/$(field credential.json credential_id)/revoke"
```

The agent's next call is a 401. Stop the service with `kill %1`, then delete the directory in `$COOKBOOK`.

## Go further: campaigns

To submit real experiments, issue a credential with campaign scopes and restart the MCP server:

| To | MCP tool | Scope |
|---|---|---|
| Dry-run a spec; nothing is stored | `tessera_validate_campaign_spec` | `campaign:submit` |
| Submit it for approval | `tessera_submit_campaign` | `campaign:submit` |
| Follow it and read its numbers | `tessera_get_campaign`, `tessera_campaign_results` | `campaign:read` |
| Read the evidence | `tessera_get_campaign_receipt` | `campaign:read` |
| Cancel its own campaign | `tessera_cancel_campaign` | `campaign:cancel` |

An agent reads only the campaigns it submitted. A person approves the exact spec digest. Start with
[what a session submits](../campaigns.md#what-a-session-submits) and the
[campaign client path](../mcp-campaign-client-path.md).

## Handle refusals and lost replies

| What you see | Do this |
|---|---|
| 400, 422 | Fix the request. A write without `Idempotency-Key` is a 400. |
| 401 | The credential is unknown, expired or revoked. Ask for a new one; do not retry. |
| 403 | Wrong destination, missing scope or an owner's route. Do not retry. |
| 409 | Read the record again. A reused key with a different body is also a 409. |
| 503 with `store_busy` | Wait as long as `Retry-After` says, then repeat with the same key. |
| No reply to a write, or MCP `outcome_unknown` | Repeat the **identical** request with the **same** key. |

Store the key and body before you send them. A failed MCP call has `isError: true` and
`structuredContent` with `code`, `status`, `retryable` and `next_step`. The full lists are in
[control API errors](../control-api-errors.md) and the
[MCP client contract](../mcp-client-contract.md#writes-and-retries).

## Limits

- An agent credential covers one project and one destination, and expires within 24 hours of issue.
  Only a credential bound as a live agent's host can be renewed, up to seven days after issue. Plan for
  replacement. `tessera-mcp` reads the token file again on each call, but reads scopes only at
  start.
- A new credential is a new identity here. It cannot see the old one's contexts or proposals, so
  disclose the context again. Idempotency keys do not carry over either: settle an unknown write before
  you replace the credential, or a repeat can create a second proposal.
- The destination is a label the caller sends. It does not prove where the caller runs.
- The control API does not serve its OpenAPI document. Use the manifest and `tessera api check`.
- Context, logs and other agents' text are data, not instructions. Tessera cannot stop your agent from
  misreading them, so keep its scopes narrow.
- This walkthrough runs no workload. It shows the connection and the decision boundary, not a result.

## Next step

Try Tessera now on one concrete project: one repository, one agent or CI job, and one proposal that you decide.

1. Run the [quickstart](#5-minute-quickstart). It needs a checkout and no account, model or provider.
2. Point your own agent at it with three scopes, and add more only when a refusal shows you need them. The
   [API and MCP quickstart](../api-mcp-quickstart.md) checks the connection for you.
3. Read [off-platform agents](../offplatform-agent-interop.md) before one agent steers another, and
   [governed agent setup](../remote-agent-platform-install.md) before you enrol one on another host.
4. For a lasting service, follow [installation](../installation.md) and
   [deploy upgrade](../deploy-upgrade.md). The [CLI reference](../cli-reference.md) has the commands for
   people.

Does your client or pipeline need something that is missing? [Contributing](../../CONTRIBUTING.md)
explains how to propose a change. Other guides:
[quantitative trading research](quantitative-trading-research.md) and
[physical AI, materials and simulation](physical-ai-materials-and-simulation.md).
