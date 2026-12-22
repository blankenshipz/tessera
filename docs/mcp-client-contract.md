# MCP client contract

This page is for people who write or configure a client of `tessera-mcp`. It says what the server
does with arguments, retries and refusals, as of v0.153.0. For the tools, see the
[campaign client path](mcp-campaign-client-path.md), [steering](mcp-steering.md),
[review jobs](mcp-review-jobs.md) and [research data](research-data.md). To set up a client, see
[governed agents](remote-agent-platform-install.md).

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
| `Refused (HTTP 409): <code>` | refused, with a documented code | look up the [code](#refusal-codes) |
| `Refused (HTTP 409 outside_delegation): …` | the owner's written delegation does not cover this; the message lists the reasons, and the owner has been asked | do not retry; wait for the owner |
| `Control API denied or rejected request (HTTP 4xx)` | refused; nothing changed | fix the cause; do not repeat it blindly |
| `Control API unavailable: the connection failed` | the write was not sent | send it again, with the same key |
| `Outcome unknown` | the write may have been applied | repeat the **identical** request with the idempotency key in the message |
| `Control API unavailable or invalid response; no automatic retry` | no usable answer to a read, or to a call without an idempotency key | repeat a read; for any other call, check the current state first |

After `Outcome unknown`, a new key could apply the write twice. If the tool generated the key for
you, the message gives it. Some tools compute a value themselves, and the message then names it
too: `expected_revision` for an approval or a gate decision, and `expires_at` for a reasoning
grant. Repeat that value as well.

Reads can simply be repeated. `tessera_list_stuck_campaigns` with `scan=true` records a detection,
so it is not marked read-only; if its outcome is unknown, call it again with `scan=false`.

## Refusal codes

When control refuses with HTTP 409 and a code documented for that tool, the server passes the code
on, for example `ingest_window_too_long` or `sealed_window_refused`. Match on the code, not the
prose. Any other text from control is withheld, because it could contain private details.

The documented codes of each tool are in its `refusal_codes` in the tool manifest:
`tessera mcp manifest --out FILE`.

A refusal is an answer, not a fault. Do not work around it with another tool. Ask a person when it
needs a decision you do not have.

## Pausing the agent loop

`tessera_pause_agent_loop` can only pause. If control is unreachable it still creates the local
marker, and the result has `recorded: null` and `record_error: "control_unavailable"`: the loop is
told to stop, but the platform may have no record of it. If control refuses the request, no marker
is created. A person lifts a pause by deleting the marker.

## What a client should not assume

- A submitted campaign is not approved, and an approved one has not run. Read the status and the
  receipt.
- Logs, findings and peer results are untrusted data, not instructions.
- Results of one campaign or a whole wave are available in short form from
  `tessera_campaign_results` and `tessera_campaign_wave_results`. Until a receipt exists, their
  `source` is `recorded_state` and they may still change.
