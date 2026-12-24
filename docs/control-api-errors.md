# Control API error responses

This page lists the answers the control API gives when a request fails, and what a client
should do with each. A failure is JSON with a `detail` string, except a refused `Host` header
(plain text, below) and `GET /health/ready`, whose 503 is the readiness report. Some failures
also carry a stable `code`; match on the code or the status, not on the prose. To set up and check
a connection first, see the [API and MCP quickstart](api-mcp-quickstart.md).

| Status | Body | Meaning | What to do |
| --- | --- | --- | --- |
| 400 | `{"detail": ...}` | The request was refused as invalid, for example a mutation without `Idempotency-Key` or a body that does not match its `Content-Length`. | Fix the request. |
| 400 | `Invalid host header` (`text/plain`, not JSON) | The `Host` header is not one this deployment serves. | Use the configured address. |
| 401 | `{"detail": "Unauthorized", "code": "unauthorized"}`, header `WWW-Authenticate: Bearer` | No credential, or one that is malformed, unknown, expired or revoked. | Send `Authorization: Bearer <token>` with a valid credential. Retrying the same credential cannot help. |
| 401 | `{"detail": "Invalid authentication header.", "code": "unauthorized"}`, header `WWW-Authenticate: Bearer` | More than one `Authorization` header, or one that is too long. | Send exactly one, holding only the credential. |
| 401 | `{"detail": "Provider input ticket is not valid.", "code": "unauthorized"}` | The `/provider-inputs/` routes take `Authorization: Ticket <ticket>`; it is missing, malformed, expired or revoked. | The worker needs a new ticket. |
| 403 | `{"detail": ...}` | The credential is valid but may not do this, or the record is outside its scope. | Do not retry; ask for the needed scope. |
| 404 | `{"detail": ..., "code": "not_found"}` | No such record, or one this credential cannot see; the two are not told apart. Some routes give a more specific `code`, for example `project_not_found`. | Check the id with the matching list route. |
| 404 | `{"detail": "Not Found"}`, no `code` | No such route in this release. | Check the path. |
| 405 | `{"detail": "Method Not Allowed"}`, header `Allow` | The route exists, but not for this method. | Use a method `Allow` names. |
| 408 | `{"detail": "Request body deadline exceeded."}` | The body did not arrive within 30 seconds. | Send it again; a write repeats with the same idempotency key. |
| 409 | `{"detail": ...}`, sometimes `code`, `reason`, `status` | The record's current state does not allow this, a stale `expected_revision`, or an idempotency key reused for a different request. | Read the record again before deciding. |
| 413 | `{"detail": "Request body exceeds the byte limit."}` | The body is over the deployment's limit (24 MiB unless the operator lowers it). Agent provenance takes at most 16 KiB and answers `Provenance body too large.` | Send a smaller body. |
| 422 | `{"detail": "Invalid request."}` | The body or query failed validation. Research-module routes add `"code": "invalid_request"`. Campaign routes also name the fields and why, never the submitted values. | Fix the fields. |
| 422 | `{"detail": "Invalid request.", "code": "invalid_request"}` | On any route: a JSON body with a string or key holding a lone UTF-16 surrogate (such as `"\ud800"`), refused before anything is stored, or an integer outside SQLite's 64-bit range. | Fix the value. |
| 422 | `{"detail": ...}`, sometimes `code` | A route's own check of the values, for example a campaign wave (with `errors`). | Fix what `detail` names. |
| 500 | `{"detail": "Internal server error.", "code": "internal_error"}` | An unexpected failure inside control. The reply never includes the exception text; the server log has the traceback. | A read can be retried later. For a write, read the current state first. |
| 503 | `{"detail": "The control store is busy; retry shortly.", "code": "store_busy"}`, header `Retry-After: 1` | The store was locked by another writer. | Wait at least one second and retry; a write repeats with the same idempotency key. |
| 503 | `{"detail": "Control plane is not ready."}`, no `code` | The state cannot be served, for example its schema needs a migration. | Wait until `GET /health/ready` answers 200. |

## Recorded refusals

Some routes record a refusal as a receipt and answer with `status: "refused"` and `reason`
(provider registration, provider trust reload, storage retention) or `refusal` and `message`
(the Salad group-state read). Those answers also carry `detail`, equal to `reason` or
`message`, so a client that reads only `detail` sees the same text.

## Pagination bounds

List routes take `offset` (or a cursor such as `after`) and `limit`. An `offset` or cursor
below 0, above 2^63 - 1 (the largest integer the store holds), or a `limit` outside the route's
range is a 422 `Invalid request.`.

## Schema

The control API does not serve its OpenAPI document (`GET /openapi.json` is a 404); the app
generates it in process. The contract tests check that it generates without duplicate routes or
operation ids and that every component schema is valid JSON Schema.

Over MCP, the same failures reach the client as tool errors with advice; see the
[MCP client contract](mcp-client-contract.md#writes-and-retries).
