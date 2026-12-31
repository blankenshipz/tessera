# Control API and MCP quickstart

This page is for developers who call the REST control API directly or connect an MCP client. It
goes from a new local service to a checked connection, then lists what to do when a check fails.
You need a trusted checkout and the tools named in the [quickstart](quickstart.md); for an
installed wheel, see [installation](installation.md).

## Start a local control API

```sh
uv sync --locked --extra mcp
uv run --locked tessera init --state-dir .tessera    # once, in a new state directory
uv run --locked tessera serve --state-dir .tessera --port 8765
```

The service listens on `127.0.0.1`. The three health routes need no credential:

```sh
curl -i http://127.0.0.1:8765/health/live
curl -i http://127.0.0.1:8765/health
curl -i http://127.0.0.1:8765/health/ready
```

| Route | Healthy reply | Meaning |
| --- | --- | --- |
| `GET /health/live` | 200 `{"status":"live"}` | The process answers. |
| `GET /health` | 200 `{"status":"ok"}` | The same, kept for older probes. |
| `GET /health/ready` | 200 with `"status":"ready"` | The service can do work. Otherwise it is a 503, and `reason` says why. |

## Credentials

Every other control route needs `Authorization: Bearer <token>`. Keep each credential in a regular
file that you own, with mode 0600. Never type a token into a command, an environment variable, a
client configuration, a prompt or a log.

`tessera init` writes the owner credential to `.tessera/owner.header`. That file holds the whole
header line, so `curl` can read it directly:

```sh
curl --fail-with-body -H @.tessera/owner.header http://127.0.0.1:8765/me
curl --fail-with-body -H @.tessera/owner.header http://127.0.0.1:8765/projects
```

Other credential files, including the ones `tessera-mcp` and the checks below read, hold **only the
token**. An owner can issue a person's session credential in this form; to read with it:

```sh
curl --fail-with-body -H "Authorization: Bearer $(cat /private/path/person.token)" \
  http://127.0.0.1:8765/projects
```

The shell expands that token into `curl`'s arguments, where other users of the computer may see it
in the process list. On a shared machine use this form instead (bash or zsh):

```sh
curl --fail-with-body \
  -H @<(printf 'Authorization: Bearer %s\n' "$(cat /private/path/person.token)") \
  http://127.0.0.1:8765/projects
```

### Writes

A write also needs an `Idempotency-Key` of 1 to 128 characters; without one the reply is a 400.
After a lost reply, repeat the same body with the same key.

```sh
curl --fail-with-body -H @.tessera/owner.header \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: first-project' \
  -d '{"name":"My research bench"}' http://127.0.0.1:8765/projects
```

The reply is a 201 with the project. Its `id` is the project id an agent credential is bound to.

### Enrolled agents

An enrolled external agent has a credential for one project, one destination and a list of scopes.
A person issues it; see [governed agent setup](remote-agent-platform-install.md). It expires at most
24 hours after it is issued, so plan to issue a new one. Only a credential bound as a live agent's host
can be [renewed](agent-cli.md), each time to at most 24 hours from then and never past seven days
after issue. The agent sends its destination with each request:

```sh
curl --fail-with-body \
  -H "Authorization: Bearer $(cat /private/path/agent.token)" \
  -H 'X-Agent-Destination: planner.local' \
  http://127.0.0.1:8765/external-agent/status
```

The reply lists its `project_id`, `destination`, `actions` (scopes) and `expires_at`. A different
destination is a 403. So are `GET /me` and `GET /projects`: they are not agent routes.

An enrolled agent cannot read experiment runs. Over MCP, `tessera_experiments_list` without arguments
gives it plans and gates only; see [experiment lists](mcp-client-contract.md#experiment-lists-and-diagnostic-scores).

### OpenAPI

The control API does not serve its schema: `GET /openapi.json` is a 404. The application generates
the schema in process, and `tessera api check` checks it that way. Generating it takes several
seconds, so expect the command to pause there; `--timeout` does not cover this step.

## Connect an MCP client

`tessera-mcp` is a **stdio** server: your MCP client starts it as a child process, and it calls the
control API. It needs the `mcp` extra. The `uv sync` command above installs it; with pip, use
`pip install '.[mcp]'` in a checkout, or `pip install 'tessera-control[mcp]'` where your package
source has the distribution.

It reads references from its environment, never a token:

| Variable | Value |
| --- | --- |
| `TESSERA_CONTROL_URL` | Control API origin. Plain HTTP is accepted only for `127.0.0.1`, `localhost` and `[::1]`. |
| `TESSERA_AGENT_TOKEN_FILE` | Path of the agent's credential file |
| `TESSERA_PROJECT_ID` | Project the credential is bound to |
| `TESSERA_AGENT_DESTINATION` | Destination the credential is bound to |
| `TESSERA_CONTROL_CA_FILE` | Optional: PEM CA bundle for a private HTTPS certificate |

Many clients take a JSON entry like this one; check your client's documentation for its exact format.
Use absolute paths, and the **path** of the credential file, not its content:

```json
{
  "mcpServers": {
    "tessera": {
      "command": "/absolute/path/to/tessera-env/bin/tessera-mcp",
      "args": [],
      "env": {
        "TESSERA_CONTROL_URL": "http://127.0.0.1:8765",
        "TESSERA_AGENT_TOKEN_FILE": "/private/path/agent.token",
        "TESSERA_PROJECT_ID": "project_EXAMPLE",
        "TESSERA_AGENT_DESTINATION": "planner.local"
      }
    }
  }
}
```

Give an agent its own credential, never the owner's. The server reads the scopes once, at start, so
restart it after they change. The [MCP client contract](mcp-client-contract.md) covers arguments,
retries and refusals.

To write the tool list with input schemas and refusal codes to a file, without network access:

```sh
tessera mcp manifest --agent-view --out tool-manifest.json
```

`--agent-view` keeps only the tools an MCP server exposes or a run may call.

## Check the connection

In a checkout, put `uv run --locked` before each command.

```sh
tessera api check          # the control API
tessera mcp check          # the MCP server's tools, and a real handshake
tessera api check --mcp    # both
```

The checks are read-only. They send only `GET` requests, call no MCP tool and never print a token.
`api check` sends your credential only after the server has refused a missing and an invalid one.
Without a credential, the parts that need one are a `WARN`, which does not fail the run.

```sh
tessera api check --mcp --control-url http://127.0.0.1:8765 \
  --token-file /private/path/agent.token \
  --project-id project_EXAMPLE --destination planner.local
```

Example output (tool and path counts change between versions; the tool list is shortened here):

```text
PASS  api.url              http://127.0.0.1:8765
PASS  api.live             GET /health/live: HTTP 200, status live
PASS  api.health           GET /health: HTTP 200, status ok
PASS  api.ready            GET /health/ready: HTTP 200, status ready
PASS  api.openapi          schema generated in process from this installation (the server does not serve it, which is the default): 565 paths
PASS  auth.missing         GET /me with no credential: HTTP 401, Bearer challenge
PASS  auth.invalid         GET /me with an invalid credential: HTTP 401, Bearer challenge
PASS  auth.credential      GET /external-agent/status: HTTP 200; expires_at 2030-01-01T00:00:00Z; scopes campaign:read
PASS  mcp.manifest         the shipped manifest: 186 MCP tools
PASS  mcp.registry         186 registered tools equal the manifest
PASS  mcp.live.initialize  initialized with protocol 2025-11-25
PASS  mcp.live.tools       44 live tools, each equal to the manifest
WARN  mcp.live.optional    142 manifest tools are not offered by this server: ... (+130 more; --json lists all)
      hint: Expected unless you need one: the credential's scopes and the server's switches decide which tools it offers.
Result: ok (12 passed, 1 warning, 0 failed)
```

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | No check failed. There may be warnings, including checks that were skipped. |
| 1 | At least one check failed. |
| 2 | Usage error, such as an unknown flag or a value out of range. |

For scripts, `--json` prints one object with `ok`, `checks` (each with `id`, `status`, `message` and
`hint`) and `summary` (`pass`, `warn` and `fail` counts).

### Flags

Both commands take these. A flag overrides its environment variable.

| Flag | Default | Use |
| --- | --- | --- |
| `--control-url` | `TESSERA_CONTROL_URL`, else `http://127.0.0.1:8765` | Control API origin |
| `--token-file` | `TESSERA_AGENT_TOKEN_FILE` | File that holds only a token |
| `--destination` | `TESSERA_AGENT_DESTINATION` | Destination of an agent credential |
| `--project-id` | `TESSERA_PROJECT_ID` | Project of the credential, for the MCP server |
| `--ca-file` | `TESSERA_CONTROL_CA_FILE` | PEM CA bundle for HTTPS |
| `--manifest` | in a source checkout, its `docs/agent-tools/platform-agent-manifest.json` | Tool manifest to compare with. An installed wheel does not contain one: without this flag the check builds a manifest from the installation itself, which is a `WARN` because the comparison is not independent. |
| `--server-command` | this Python's `tessera_mcp.server` | Command that starts the MCP server, as one quoted string; no shell is used |
| `--max-bytes` | 4194304 | Largest reply, or MCP server output, to read |
| `--mcp-timeout` | 20 | Seconds for the whole MCP handshake, server start included. Ending the server afterwards can take up to about 4 seconds more. |
| `--offline` | off | Use no network and start no server; check only the local schema or tool list |
| `--json` | off | Print JSON |

`--timeout` differs: in `api check` it is the limit for each request (default 5 seconds), and in
`mcp check` it is another name for `--mcp-timeout`. Both limits must be over 0 and at most 120.
Only `api check` has `--mcp`.

### What each check does

| Check id | What it checks |
| --- | --- |
| `api.url` | The URL is an origin without credentials, and HTTPS unless it is local. |
| `api.ca_file` | Shown only when the CA file cannot be used. |
| `api.live`, `api.health`, `api.ready` | The three health routes. |
| `api.openapi` | The schema is OpenAPI 3, its references resolve and operation ids are unique. |
| `auth.missing`, `auth.invalid` | `GET /me` answers 401 with a Bearer challenge to no credential and to an invalid one. |
| `auth.credential` | The credential file is private and its token works: `GET /me`, or `GET /external-agent/status` for an enrolled agent. |
| `mcp.manifest` | The tool manifest can be read. |
| `mcp.registry` | The tools this installation can register equal the manifest. |
| `mcp.live` | Shown when the handshake was not tried, with the reason. |
| `mcp.live.initialize` | The server starts and speaks the expected protocol version. |
| `mcp.live.scopes` | Shown only when the server could not read the credential's scopes. |
| `mcp.live.tools` | Each tool the server lists equals its manifest entry. |
| `mcp.live.optional` | Manifest tools that this server does not offer. |

## Troubleshooting

Start with the first `FAIL`; later checks often depend on it. Each one prints a hint.

| What you see | Check id | What to do |
| --- | --- | --- |
| The connection was refused or failed | `api.live` | Start `tessera serve`, or correct the host and port in `--control-url`. |
| No complete reply within the limit | `api.live` or another request | Check that the service is running and reachable. If it is only slow, raise `--timeout`. |
| The TLS connection failed | `api.live` | Check the certificate and its host name. For a private CA, give `--ca-file`. |
| The CA file is missing, unreadable or not PEM | `api.ca_file` | Give a readable PEM bundle. |
| Remote control endpoints require verified HTTPS | `api.url` | Use `https://` for any host that is not local. |
| HTTP 3xx redirect (not followed) | any `api.*` or `auth.*` | Use the final origin. A proxy or login page may be answering. |
| Not JSON, or not valid JSON | any `api.*` or `auth.*` | Another service or a proxy may be answering. A plain-text 400 `Invalid host header` means that the service does not serve that host name; use its configured address. |
| HTTP 503 with a reason | `api.ready` | Wait for startup to finish, then read the service's log. A state directory from an older release may need `tessera migrate`; back it up first, as [installation](installation.md#credential-expiry-interruption-and-recovery) says. |
| HTTP 503, expected 401 | `auth.missing`, `auth.invalid` | Fix `api.ready` first. If it passes, the store was probably busy; run the check again. |
| 503 with code `store_busy` in your own client | none | Wait as long as `Retry-After` says, then retry. Repeat a write with the same idempotency key. |
| The credential file is refused or unavailable | `auth.credential` | Use a regular file, not a symlink, that you own: `chmod 600 FILE`. It must hold only the token, so `owner.header` does not work here. |
| HTTP 401 with the credential | `auth.credential` | The token is unknown, expired or revoked. Issue or renew it; a retry cannot help. |
| HTTP 403 with the credential | `auth.credential` | For an enrolled agent, give the exact `--destination` it was enrolled for. |
| 403 on another route in your own client | none | The credential lacks the scope or may not use that route. Ask for the scope; do not retry. |
| The `mcp` package or extra is missing | `mcp.registry`, `mcp.live`, `mcp.manifest` | Install the `mcp` extra in the same environment as `tessera`. |
| No value for some `TESSERA_*` variables | `mcp.live` | Set them, or give `--token-file`, `--project-id` and `--destination`. |
| No shipped manifest was found | `mcp.manifest` | Give `--manifest FILE` from the release you want to compare with. Without it, the check builds a manifest from this installation, so the comparison is not independent. |
| This installation's tools differ from the manifest | `mcp.registry` | Compare the versions. After changing a tool in a checkout, write the manifest again with `tessera mcp manifest`. |
| Live tools differ from the manifest | `mcp.live.tools` | The server and the manifest are from different versions; update the older one. |
| The server does not start or does not answer | `mcp.live.initialize` | Follow the hint. Run `tessera-mcp` by hand to see its log, or raise `--mcp-timeout`. |
| The server could not read the scopes | `mcp.live.scopes` | Run `tessera api check` with the same credential and destination. |
| An optional tool is missing | `mcp.live.optional` | Compare the scopes in `auth.credential` with those the tool needs, then restart the MCP server. Some tools need a server switch; see `tessera-mcp --help`. |

## Next

- [Control API error responses](control-api-errors.md): each status, its body and what to do.
- [MCP client contract](mcp-client-contract.md): arguments, retries and refusal codes.
- [Governed agent setup](remote-agent-platform-install.md): enrolling an agent.
- [Steering tools](mcp-client-contract.md#steering-tools): pause and resume campaigns and agents, and read
  the experiments that agents proposed. The hosted-agent tools are on the owner seat only: a separate
  server started with `--agent-talk-tools` and a person's own credential.
- [Trading API, MCP tools and commands](trading-api-and-mcp.md): tools of the optional Trading
  plugins. They are not in the shipped manifest.
- [Campaign client path](mcp-campaign-client-path.md): campaign tools and the scopes they need.
