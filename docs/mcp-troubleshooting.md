# Troubleshooting the Tessera MCP server

The MCP server keeps its startup and denial messages short and fixed on purpose, so that a
credential, an address or a response body never reaches the MCP host's logs. The cost is that one
line can stand for several faults. This page and the setup doctor supply the missing detail.

## Run the doctor

```sh
python -m tessera_mcp.doctor
python -m tessera_mcp.doctor --probe
python -m tessera_mcp.doctor --json
```

Use the Python environment that Tessera is installed in, the same user, and the same environment
variables as the server entry in your MCP host. A shell that lacks those variables tests the
shell, not the server.

The doctor runs five checks in order. A check that depends on a failed one is skipped, and the
probe runs only when every other check passed.

| Check | What it does |
|---|---|
| `installation` | Looks for the MCP SDK, which the server needs, without importing it. |
| `configuration` | Reads the variables under [Setup codes](#setup-codes) with the server's own rules. |
| `credential` | Opens the credential file with the server's own rules and discards the token. A path that is not a regular file is refused without opening it. |
| `ca_bundle` | Loads the CA bundle if one is set. A path that is not a regular file is refused without opening it. The server does not check this at startup. |
| `control_probe` | Only with `--probe`: makes one authenticated `GET /external-agent/status`, the read the server uses at startup to learn its scopes, checks that the credential belongs to `TESSERA_PROJECT_ID`, and lists the scopes granted. |

The doctor changes nothing and is offline unless you pass `--probe`. It never prints the token,
the endpoint or a file path: output is limited to variable names, scope names and fixed text.

Use `--probe` only with an enrolled agent credential: a refusal (`MCP-NET-002`) is expected when
the configured credential is a person's credential, as used by the separate operator servers.

A credential file that other users can access gives:

```text
[pass] installation: the MCP SDK is installed
[pass] configuration: the required settings are present and well formed
[FAIL] credential: The credential file is not a private regular file, or it is too large.
    code: MCP-CRED-001
    detail: is accessible by group or others
    hint: Set TESSERA_AGENT_TOKEN_FILE to a regular file, not to a directory or an empty value. The file must be owned by the user running the server, with no group or other access (chmod 600) and at most 8192 bytes; never loosen its permissions. A service manager's root-owned 0400 or 0440 file directly in $CREDENTIALS_DIRECTORY is also accepted.
[pass] ca_bundle: not set; system trust is used
[skip] control_probe: not run; use --probe to contact control
MCP setup has 1 problem(s)
```

Exit status is `0` when no check failed, `1` when one did, and `2` for a usage error. A skipped
check is not a failure, so `0` without `--probe` says nothing about whether control accepts the
credential.

`--json` prints an object with these fields:

- `schema`: always `tessera.mcp.doctor.v1`.
- `ok`: true when no check failed.
- `checks`: one object per check, with `id`, `status` (`pass`, `fail` or `skipped`), `code`,
  `summary`, `hint` and `detail`. The last two and `code` are null when they do not apply.
- `actions`: the sorted scopes granted; present only when the probe passed.

A failed check has no code in two cases. "The Tessera MCP client cannot be imported" means the
installation is broken; reinstall Tessera. "Unrecognised configuration error" means the doctor
does not know the server's message; report it. A missing `mcp` extra has its own code,
`MCP-CFG-007`.

## Startup messages

The server has three fixed startup lines. It writes them to stderr, which most MCP hosts keep in
a per-server log.

`MCP-START-001`: a setting or the credential file is invalid. The server exits with status 2.
Run `python -m tessera_mcp.doctor` to see which one.

```text
Tessera MCP configuration/credential reference invalid
```

`MCP-START-002`: the server is running, but without its optional tools, because it could not read
the credential's scopes. Despite the wording, control may be reachable: a refused credential or an
unusable CA bundle gives the same line. Run `python -m tessera_mcp.doctor --probe`, fix the cause,
then restart the MCP server.

```text
Tessera MCP: the credential's scopes could not be read from the control API, so the scope-gated optional tools were not registered. Restart this server once control is reachable.
```

`MCP-START-003`: the server is running, but without the installed trading tools, because control
did not confirm that the trading module is enabled. Run `python -m tessera_mcp.doctor --probe`,
check that its `scopes:` line has `modules:read` and that the trading module is enabled in control
(the probe does not check the module), then restart the MCP server.

```text
Tessera MCP: the control API did not confirm that the trading module is enabled, so the installed trading tools were not registered. Control may be unreachable, its module endpoint may be unavailable, or the credential may lack modules:read. Restart this server once that is fixed.
```

## Setup codes

Four variables are required: `TESSERA_CONTROL_URL`, `TESSERA_AGENT_TOKEN_FILE`,
`TESSERA_PROJECT_ID` and `TESSERA_AGENT_DESTINATION`. `TESSERA_CONTROL_CA_FILE` is optional.

| Code | Meaning | What to do |
|---|---|---|
| `MCP-CFG-001` | A required variable is not set. | Set all four in the MCP host's server entry; `detail` names the unset ones. |
| `MCP-CFG-002` | The control endpoint is not a plain http(s) origin, or cannot be parsed as a URL. | Set `TESSERA_CONTROL_URL` to `scheme://host[:port]` only, such as `https://example.org`: no path, query, fragment or `user:password`. |
| `MCP-CFG-003` | The control endpoint uses plain http for a host that is not loopback. | Use https, with `TESSERA_CONTROL_CA_FILE` for a private CA. Plain http is accepted only for `localhost`, `127.0.0.1` and IPv6 loopback, written `http://[::1][:port]`. |
| `MCP-CFG-004` | The project or destination is empty, or the destination is too long. | Set `TESSERA_PROJECT_ID` and `TESSERA_AGENT_DESTINATION`; the destination must be exactly as enrolled and at most 256 characters. |
| `MCP-CFG-005` | The destination contains a line break. | Remove it from `TESSERA_AGENT_DESTINATION`. |
| `MCP-CFG-006` | The CA bundle cannot be loaded. | Point `TESSERA_CONTROL_CA_FILE` at a readable PEM bundle, such as `/absolute/path/to/ca.pem`, or unset it to use system trust. |
| `MCP-CFG-007` | The MCP SDK is not installed, so the server cannot start. | Install Tessera with its `mcp` extra in the Python environment that runs the server; see [installation](installation.md). |
| `MCP-CRED-001` | The credential file is not a private regular file, or it is too large. | Set `TESSERA_AGENT_TOKEN_FILE` to a regular file, not to a directory or an empty value. The file must be owned by the user running the server, with no group or other access (`chmod 600`) and at most 8192 bytes. Never loosen its permissions. A service manager's root-owned `0400` or `0440` file directly in `$CREDENTIALS_DIRECTORY` is also accepted. |
| `MCP-CRED-002` | The credential file cannot be opened. | Point `TESSERA_AGENT_TOKEN_FILE` at an existing file the server's user can read, not at a symbolic link. |
| `MCP-CRED-003` | The credential file is empty, is not text, or has whitespace inside the token. | Re-enroll rather than editing the file. |
| `MCP-NET-001` | Control was unreachable, timed out, failed TLS verification or gave an unusable answer. For the probe, that includes a scope list that is missing or malformed. | Check that the control service is running and that the endpoint and any CA bundle are right. The request is not retried automatically. |
| `MCP-NET-002` | Control answered with an error status. The doctor puts the status in `detail`; the body is never relayed. | See the statuses below. |
| `MCP-NET-003` | The credential is enrolled in a different project than `TESSERA_PROJECT_ID`. Only the probe reports this, and it prints neither project. | Set `TESSERA_PROJECT_ID` to the project the credential was enrolled in, or enroll a credential for the intended project. |

For `MCP-CRED-001` and `MCP-CRED-002`, `detail` usually says what is wrong with the file, for
example "does not exist". `MCP-CRED-003` has no `detail`. For `MCP-CFG-006`, `detail` is "is not a
regular file" when the path is, for example, a directory or a named pipe, and is otherwise absent.

For `MCP-NET-002`, the adapter sees only the status, so these are likely causes, not a diagnosis:

- 401 or 403 usually means that the credential expired, was revoked, or does not match the
  enrolled destination or project. Renew it or re-enroll; see
  [credential recovery](installation.md#credential-expiry-interruption-and-recovery).
- 404 means that the record is absent or outside the project.
- 5xx is a fault in control. See its logs.
- 3xx: redirects are not followed; point `TESSERA_CONTROL_URL` at the final origin.

If the server starts but a tool is missing from the list, the credential usually lacks that tool's
scope. Compare the tool's scope with the `scopes:` line printed by `--probe`. Scopes are read once
at startup, so restart the server after they change.

## Tool error codes

The server does not emit these codes, or any other code on this page. They are stable lookup keys
for its fixed error texts. To look up a message you received, or to list every code:

```sh
python -m tessera_mcp.doctor --explain "<error text>"
python -m tessera_mcp.doctor --list
```

Both also accept `--json`; neither can be combined with `--probe`. `--explain` exits with status
`1` when no known text matches.

| Code | Text in the error | Meaning | What to do |
|---|---|---|---|
| `MCP-TOOL-001` | `the connection failed, so the request was not sent` | Nothing reached control, so nothing was applied. | Repeat the identical call with the same idempotency key once control is reachable. |
| `MCP-TOOL-002` | `the control API may have applied this write` | The answer to a write was lost, so its outcome is unknown. | Repeat the identical request with the idempotency key in the message. A new key could apply it twice. |
| `MCP-TOOL-003` | `Refused (HTTP 409 outside_delegation)` | The request does not meet the delegation's written rule. | Do not retry in a loop; a person decides. The message says whether the owner was asked. |
| `MCP-TOOL-004` | `Refused (HTTP 409):` | Control refused the request for the reason after the colon. | Fix the request for that reason; do not retry it unchanged. |
| `MCP-TOOL-005` | `Extra inputs are not permitted for `, then the tool name | The call used argument names the tool does not accept. Nothing was sent. | Resend using only the accepted arguments the message lists. |

A tool can also return the two network errors from [Setup codes](#setup-codes):

- `MCP-NET-001`: `Control API unavailable or invalid response`
- `MCP-NET-002`: `Control API denied or rejected request (HTTP`, followed by the status

## Related

- [MCP client contract](mcp-client-contract.md)
- [Runtime references](mcp-full-workflow.md#runtime-references) for the MCP server
- [Credential expiry, interruption and recovery](installation.md#credential-expiry-interruption-and-recovery)
- [Steering a campaign over MCP](mcp-steering.md)
