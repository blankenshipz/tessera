# Outbound MCP broker

The broker connects Tessera to MCP servers that other people run. It is a separate process that
opens the connection, compares what the server declares with what a person approved, and contains
what comes back. The [client contract](mcp-client-contract.md) covers the opposite direction: your
MCP client talking to Tessera.

**What works today.** The broker process, its socket protocol, both systemd units and the live
harness exist and have tests against a local fake server. These limits remain:

- **Limited use.** With `--mcp-broker-socket`, the control plane uses the broker to
  [test a connector](mcp-connectors.md#routes). It also serves agent-only routes under
  `/projects/{project_id}/agent-external-tools` that list, preview and commit granted tools.
  Both sides are off by default: see [Hosted agents](#hosted-agents).
- **No sign-in.** The broker has no operation to start an OAuth sign-in, exchange a code or revoke a
  token.
- **No secret custody.** Every request that names a secret is refused as `custody_unavailable`, so
  the service can reach only servers that need no token. The live harness can use a token, because
  it reads one itself.

## Hosted agents

Two settings let a [hosted agent](hosted-agents.md) use the connector tools it was granted:

1. `tessera serve --mcp-destination-data-classes FILE` names what each agent destination may receive.
   The file is a JSON object. A destination is written as it was enrolled, and the classes are
   `public`, `private_derived` and `private`:

   ```json
   {"agents.local": ["public", "private_derived"]}
   ```

   The service user must own the file, and nobody else may write it. A file that is unsafe or
   malformed stops the start. Without the setting, or for a destination that is not named, every
   call is refused as `data_class_refused`. A change needs a restart.
2. `--external-mcp-tools` on the agent host service lists each agent's granted tools at its start.
   Name the tools in the agent's profile. If the listing fails, the log has the warning
   `external_tools_unlisted` or `external_tools_malformed`. An agent whose profile names such a tool
   is then refused as `external_tool_not_granted` and tried again; any other runs without them.

Neither setting grants anything. The control plane checks the grant, the approval and the taint of
every call.

## Process isolation

```text
agent host -> control plane -> Unix socket -> MCP broker -> egress proxy -> HTTPS MCP server
```

| Process | Decides or does | Never has |
| --- | --- | --- |
| Agent host | asks for a tool by its exposed name | the endpoint, the token, a route to the server |
| Control plane | authorizes, stores approved snapshots, records results | a connection to the MCP server |
| MCP broker | connects, checks declarations, contains answers | a database, a control-plane credential |
| Egress proxy | opens tunnels to allowlisted hosts | the token or any plaintext: TLS is end to end |

The first two rows describe the intended caller. The broker keeps no state between requests: the
connector's configuration and the approved snapshot arrive with each request. A request can name a
sealed secret, but has no field that carries one.

## Transport and address checks

- **Streamable HTTP only.** There is no stdio transport, so the broker never starts a server
  process. It speaks HTTPS on port 443, with certificate and host name checks always on.
- **DNS names only.** An IP address in any spelling, user information, a fragment or another port is
  refused. The host must be in the connector's own allowlist of 1 to 32 exact `host:443` entries.
- **No redirects.** Every 3xx answer is refused.
- **No server requests.** Sampling, elicitation and roots are not offered. A server that sends such
  a request ends the exchange.
- **No instructions.** The `instructions` text from the handshake is discarded.
- **Limits.** 20 seconds for each exchange, 4 MiB for each answer, 512 tools. Nothing is retried.

Name resolution depends on the mode:

| Mode | Who resolves and connects | Address check |
| --- | --- | --- |
| Proxy (`--proxy-url`) | the egress proxy | `is_public_address` |
| Direct (no `--proxy-url`) | the broker | `is_public_address`, and also no multicast, reserved, mapped, NAT64, 6to4 or Teredo address |

Both modes resolve the name once per connection, refuse it if **any** address fails the check, and
connect only to the addresses they checked. A name that later resolves elsewhere gains nothing.

`is_public_address` accepts only globally routable addresses. It refuses, for example:

- loopback: `127.0.0.0/8`, `::1`;
- private: `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`;
- link-local, which includes cloud metadata services: `169.254.0.0/16`, `fe80::/10`;
- carrier-grade NAT, `100.64.0.0/10`, and the documentation and benchmarking ranges.

## Snapshots, digests and drift

A **snapshot** is what a person approves: the server's name and version, the protocol version, the
allowlisted hosts, the OAuth metadata digest, and each tool's name, description, schemas and
annotations. Capturing one does a handshake and `tools/list`. It calls no tool.

- Every tool and the whole snapshot have a SHA-256 digest over canonical JSON. A stored snapshot that
  does not match its own digests is refused.
- `upstream_catalog_sha256` is the platform's existing `catalog_sha256`, not a second scheme.
- A description is cut to 2048 characters for review, but its digest covers the full text. A change
  beyond the cut is still drift.
- A tool is held when its input schema cannot be checked completely and locally, for example because
  it refers to another document. A held tool is listed and cannot be called.
- The server wrote the schemas, and checking one can take very long. The snapshot is therefore built
  in a short-lived child process, like the check of a call's arguments below. The whole tool list has
  30 seconds, including the start of the child. After that the child is killed and the capture or
  health check is refused with `snapshot_invalid`.

**Drift** is a difference between the approved snapshot and what the server declares now. The report
lists each changed field as a path with its value before and after, at most 100 for each tool.

| What changed | Effect |
| --- | --- |
| Server name or version, protocol version, OAuth metadata digest or host set | quarantine the connector |
| A tool's description, schema or annotations | quarantine that tool |
| An approved tool is gone | quarantine that tool |
| A new tool | nothing is quarantined; the tool is not offered until a person reviews it |

The broker compares before the first call of a session, and again after the server announces a
change. It refuses a quarantined tool and sends no call. The broker stores nothing, so recording a
quarantine and approving a new snapshot are the control plane's work.

## Tool names

An exposed name is `mcp_<connector>_<tool>`, in lower case with other characters as `_`. It matches
`^[a-z][a-z0-9_]{1,63}$`, so it has at most 64 characters.

- **Collisions.** A name that is too long, or that two tools would share, is cut and ends in `_` and
  six hexadecimal characters of a SHA-256 over the connector id and the upstream name. Every tool of
  a colliding group gets this suffix, so the order of the server's list does not matter.
- **Stability.** An approved name never changes and is never given to another tool.
- **Sealed policy.** A name that the platform's sealed-tool policy covers is held until the
  connector's owner assigns an alias. An alias must start with `mcp_` and is checked in the same way.

## Calls

**Before sending.** Arguments are checked against the approved input schema, before any connection is
opened. An unknown or undeclared key is refused even where JSON Schema would accept it. Refusals name
the argument and never quote its value. Arguments can have at most 256 KiB.

The server wrote the schema, and even one of ordinary keywords can take very long to check. Every
check therefore runs in a short-lived child process of the broker, which does not get the broker's
environment variables, apart from Python's import path. After 10 seconds, including its start,
the child is killed and the call is refused, so one connector cannot hold up the others.

**After the answer.** Only text comes back, at most 64 KiB, marked `"untrusted": true` with its
source. Images, resources and structured content are dropped and counted.

**Token echo.** An answer that contains the connection's own token, as it is, URL-encoded, in base64
or with JSON escapes, is withheld completely. Tokens shorter than 8 characters are not searched for, because they
would match ordinary text.

**Uncertain outcomes.** After a call may have left the broker, a timeout, a dropped connection, a
5xx or 408 status, or a "request lost" error gives `tool_call_uncertain`. The tool may have run. Do
not repeat the call before you have checked its effect at the server.

Each error has a `request_sent` field. For a call, `true` means that the tool may have run, whatever
the code is: `token_echo_detected`, for example, arrives after the tool ran.

## Socket protocol

The service reads one JSON object per line and answers with one per line. A connection has one
request in progress at a time, and the service accepts 32 connections.

```json
{"id": 1, "op": "health", "params": {}}
{"id": 1, "ok": true, "result": {"custody_available": false, "egress": "proxy", "status": "ok"}}
```

A refusal has `"ok": false` and an `error` with `code`, `message`, `request_sent` and `details`.

| Operation | Required parameters | Optional parameters | Contacts the server |
| --- | --- | --- | --- |
| `ping` | none | none | no |
| `health` | none | none | no |
| `capture_snapshot` | `connector` | `secret_ref`, `aliases`, `pinned` | handshake and listing |
| `health_check` | `connector`, `snapshot` | `secret_ref` | handshake and listing |
| `call_tool` | `connector`, `snapshot`, `tool`, `arguments`, `principal_kind` | `secret_ref` | the same, then one call |

`connector` has `connector_id`, `connector`, `endpoint_url` and `egress_allowlist`, and optionally
`oauth_metadata_digest`. `principal_kind` is `service_account` or `user_delegated`. An unknown field
is refused.

If the connection closes before the answer to `call_tool`, treat the call as uncertain.

## Deploy with systemd

The units are in `deploy/systemd/` in the source tree and are not part of the installed package:
`tessera-mcp-egress-proxy.service` and `tessera-mcp-broker.service`. They expect Tessera with the
`mcp` extra in `/opt/tessera/venv`.

1. Create one system user for each unit:

   ```sh
   sudo useradd --system --user-group --shell /usr/sbin/nologin tessera-mcp-egress
   sudo useradd --system --user-group --shell /usr/sbin/nologin tessera-mcp-broker
   ```

2. Write the proxy's allowlist, `/etc/tessera/mcp-egress-allowlist.json`. It is not a secret. Keep it
   owned by root and readable by `tessera-mcp-egress`. Without this file the proxy does not start.

   ```json
   {
     "destinations": [{"host": "mcp.example.com", "port": 443}],
     "max_egress_bytes": 1073741824
   }
   ```

   `max_egress_bytes` counts both directions of all tunnels since the proxy started. When it is used
   up, the proxy refuses every new tunnel until it is restarted. It reads the file only at start, so
   restart it after a change too.

3. Install and start the units:

   ```sh
   sudo install -m 0644 deploy/systemd/tessera-mcp-egress-proxy.service \
     deploy/systemd/tessera-mcp-broker.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now tessera-mcp-egress-proxy.service tessera-mcp-broker.service
   ```

4. Check the broker. This contacts no MCP server:

   ```sh
   echo '{"id": 1, "op": "health"}' | sudo -u tessera-mcp-broker /opt/tessera/venv/bin/python -c '
   import socket, sys
   s = socket.socket(socket.AF_UNIX)
   s.connect("/run/tessera-mcp-broker/broker.sock")
   s.sendall(sys.stdin.buffer.read())
   print(s.makefile().readline())'
   ```

**Who can connect.** The socket has mode 0600, so only `tessera-mcp-broker` and root can open it. The
0750 mode of its directory does not widen that. A control plane under another user cannot connect with
the units as they are.

**Network.** The broker unit can reach loopback only (`IPAddressDeny=any`), so the proxy is its one
way out. The proxy unit needs an outside route and cannot deny every address. It denies link-local,
multicast and IPv6 private addresses, and the proxy refuses any name with a non-public address. To
make the kernel deny the private IPv4 ranges too, add
`/etc/systemd/system/tessera-mcp-egress-proxy.service.d/60-local.conf`:

```ini
[Service]
IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10
```

A DNS resolver on loopback keeps working. For a resolver in a denied range, also add its address with
`IPAddressAllow=`. The proxy listens on loopback without authentication, so any local process can use
it to reach the allowlisted hosts.

**Another port.** The default is 8118. Set `TESSERA_MCP_EGRESS_LISTEN` for the proxy and
`TESSERA_MCP_BROKER_PROXY_URL` for the broker, each in a drop-in with `Environment=`.

**Journal.** The proxy appends one JSON line for each decision and each closed tunnel to
`/var/lib/tessera-mcp-egress-proxy/egress.jsonl`: host, port, reason and byte counts, no content. It
keeps the file open, so restart the proxy after you rotate the file.

**Key delivery.** Connection secrets will be sealed with a key-encryption key. On Linux the intended
delivery is `LoadCredentialEncrypted=`, and the broker unit has the exact lines as a comment. This
version never reads that credential, so there is no reason to set it up yet.

## Live check

`dev/mcp_broker_live_harness.py` in the source tree runs the broker's client against one real server.
It is outside `tests/`, so neither pytest nor CI runs it. Run it only against a server that you are
allowed to use:

```sh
uv sync --locked --extra mcp
.venv/bin/python dev/mcp_broker_live_harness.py \
  --endpoint https://mcp.example.com/mcp --connector-id example --token-file ./token
```

| Option | Meaning |
| --- | --- |
| `--endpoint` | HTTPS URL on port 443, without a query |
| `--connector-id`, `--connector-slug` | the identity, and the name used in tool names (default: the id) |
| `--token-file` | a regular file that you or root own, with no access for group or others |
| `--token-stdin` | read the token from a pipe instead |
| `--proxy-url` | go through a loopback egress proxy; without it, connect directly |
| `--call-tool`, `--args-json` | after the listing, call this one exposed tool once |
| `--timeout` | seconds for each exchange, at most 60 (default 20) |

No option takes a token, and a wrong command line is reported without repeating it. A run does one
handshake and one listing. `--call-tool` adds a second listing and one call, which **can have real
effects** at the server.

The JSON summary has names, statuses, digests and sizes, but no descriptions and no result text. The
exit code is 0 for success, 1 when the broker refused or the tool reported an error, and 2 for a
wrong command line or an unusable token source.

## Refusal codes

| Code | Meaning |
| --- | --- |
| `invalid_endpoint` | The URL, an allowlist entry or the proxy address is not acceptable. |
| `endpoint_not_allowlisted` | The host is not in the connector's allowlist. |
| `ssrf_blocked` | Direct mode: the name resolves to a non-public address. |
| `resolve_failed` | Direct mode: the name does not resolve. |
| `connect_failed` | No connection to the server or the proxy, or the proxy could not resolve or reach the host. |
| `egress_denied` | The proxy refused the host; its journal has the reason. |
| `redirect_refused` | The server answered with a redirect. |
| `protocol_violation` | The answer is not valid for the protocol, or the server offers no tools. |
| `server_request_refused` | The server sent a request of its own. |
| `response_too_large` | An answer or the tool list is over its limit. |
| `upstream_http_error` | The server refused with an HTTP status, which is in `details`. |
| `upstream_rpc_error` | The server answered with a JSON-RPC error; its code is in `details`. |
| `upstream_unavailable` | A handshake or listing got no complete answer. |
| `tool_call_uncertain` | The call was sent and has no definite answer. The tool may have run. |
| `argument_validation_failed` | The arguments do not match the approved schema. Nothing was sent. |
| `snapshot_invalid` | A stored snapshot was altered, or the server's tool list is malformed or could not be checked in time. |
| `snapshot_drift_detected` | The connector or this tool differs from the approved snapshot. Nothing was called. |
| `tool_not_pinned` | The approved snapshot has no such tool, or its schema is not supported. |
| `token_echo_detected` | The answer contained the connection's token and was withheld. |
| `invalid_name` | A connector name, tool name or alias is not usable. |
| `name_collision` | Two tools would share one name; assign an alias. |
| `name_conflicts_sealed_policy` | The sealed-tool policy covers the name; assign an alias. |
| `custody_unavailable` | The secret cannot be opened, or is not a usable bearer token. |
| `invalid_request` | The local request is malformed, or the socket cannot be served at this path. |
| `internal_error` | The broker failed. For a call, assume that the tool may have run. |
