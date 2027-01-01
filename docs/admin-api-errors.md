# Administration API errors

When the administration API refuses a request, the answer is JSON with two fields you can rely on:

```json
{"detail": "Administrative record not found.", "code": "not_found"}
```

- `code` is a stable, lower-case identifier. Programs should branch on the HTTP status and `code`.
- `detail` is an explanation for people. Show it or log it, but do not parse it.

An answer may carry more fields; ignore the ones you do not know. If you meet a `code` that is not
listed here, handle it by its HTTP status. A refusal never repeats the values you submitted.

For what the routes do, see [Administrator setup](admin-setup.md) and
[Provider trust](provider-trust.md).

## Routes covered

| Route | Who may call it |
|---|---|
| `GET /admin/projects/{project_id}/records` | Any control credential for the project, except an enrolled external agent's; it lists only what the credential may see. |
| `POST /admin/projects/{project_id}/records` | Any control credential for the project, except an enrolled external agent's, may propose; some record kinds need the root owner. |
| `POST /admin/projects/{project_id}/records/{ident}/commands` | Depends on the command; reviews need the root owner. |
| `GET /admin/projects/{project_id}/records/{ident}/salad-setup` | The root owner, or a principal with a current delegation. |
| `GET /admin/projects/{project_id}/records/{ident}/enrollment` | The root owner. |
| `GET /admin/projects/{project_id}/audit` | The root owner. |
| `GET /admin/provider-trust` | A person, or an agent with the `provider_trust:read` scope. |
| `POST /admin/provider-trust/reload` | The root owner or an enrolled person's session. |

An enrolled external agent (a credential issued with an `external_agent` scope) cannot use any of the
`/admin/projects/` routes. It gets 403: `owner_route_denied` on the enrollment and audit routes, and
`forbidden` on the others.

## Statuses and codes

The first row of each status is its general code, used when no more specific code applies.

| Status | Code | Meaning | What to do |
|---|---|---|---|
| 400 | `invalid` | The request is malformed, for example the `Idempotency-Key` header of a write is missing, blank or longer than 128 characters. | Correct the request as `detail` says. |
| 401 | `unauthorized` | The credential is missing, wrong, expired or revoked, or is a worker credential on a route that is not owner-only. | Send a valid control credential as `Authorization: Bearer <token>`. |
| 403 | `forbidden` | The credential is valid but may not do this, or the service is held after a restore. | Read `detail`; use another credential or ask the owner. |
| 403 | `owner_route_denied` | The route is for the owner only, and the credential is an agent's, a worker's or a smoke-test approver's. | Ask the owner to make the request. |
| 403 | `automation_label_not_owner` | An automation or delegation label header was sent with a credential that is not an owner's, a worker credential included. This is checked before `owner_route_denied`, on every route. | Remove the `X-Tessera-Automation` and `X-Tessera-Delegation` headers. |
| 403 | `smoke_grant_approval_only` | A smoke-test approver credential was used for a write it is not meant for. | Use an ordinary credential. |
| 403 | `root_owner_required` | The action needs the root owner; an enrolled person's session is not enough. | Ask the root owner. |
| 403 | `admin_scope_required` | No current delegation lets this principal do this to this record. | Request a delegation, or ask for an expired one to be renewed. |
| 403 | `independent_review_required` | Only the root owner reviews proposals, and the root owner cannot review a record it proposed or whose subject it is. | Have another project principal (a person's session or an agent) submit the proposal, then have the root owner review it. A protected secret must be proposed from a person's session. |
| 403 | `remote_enrollment_unavailable` | Secret enrollment was requested from a service that does not run in the local profile. | Enroll on the machine that runs the service; see [protected enrollment](protected-secret-enrollment.md). |
| 403 | `secret_backend_unavailable` | The requested secret backend is not available. | Choose a supported backend; see [Administrator setup](admin-setup.md#secret-lifecycle-and-custody). |
| 403 | `live_enablement_unavailable` | The `enable` command is not available. | Do not retry; no credential can enable a record this way. |
| 404 | `not_found` | The project or record does not exist, or this credential cannot see it. | Check the identifiers and the credential's project. |
| 409 | `conflict` | The request does not fit the current state, or the `Idempotency-Key` was already used for a different request. | Read the current state; use a new key for a new request. |
| 409 | `revision_stale` | The record changed after you read it. | Read it again, then send the command with the new `expected_revision` and a new key. |
| 409 | `replay_stale` | A repeated request matches an earlier one, but the state has changed since. | Read the current state before you decide what to send. |
| 409 | `proposal_not_pending` | Only a record that is waiting for review can be approved or rejected. | Read the record's current state. |
| 409 | `record_terminal` | The record is already in a final state. | Create a new record if you still need one. |
| 409 | `record_limit_reached` | The project has reached its limit of 200 administrative records, deleted ones included. | Reuse or revise an existing configuration record. |
| 409 | `expiry_out_of_range` | The expiry in the request, or the stored expiry of the record you are approving or repeating a request for, is in the past or too far ahead. | Choose a time within 30 days for a secret, or 24 hours for a delegation. If a stored proposal has expired, submit a new one. |
| 409 | `secret_binding_unavailable` | A configuration refers to a secret record that is inactive, expired or for another purpose. | Refer to an active secret record with the matching purpose. |
| 409 | `provider_trust_not_configured` | The service was started without a provider trust file, so there is nothing to reload. | Ask the operator to configure one; see [Provider trust](provider-trust.md). |
| 409 | `provider_trust_refused` | The provider trust file was read and refused. The last good setting stays in force. | Correct the file as `reason` says, then reload with a new key. |
| 422 | `invalid_request` | A path, query or body value is not valid. The answer does not say which one. | Compare the request with the route's [contract](admin-setup.md#api-and-transactional-state). |

The `provider_trust_refused` answer also has `status` (always `refused`), `reason` and
`kept_digest`, the digest of the setting that stays in force.

## Examples

No credential:

```console
$ curl -s https://control.example/admin/provider-trust
{"detail":"Unauthorized","code":"unauthorized"}
```

A write without an idempotency key:

```console
$ curl -s -X POST https://control.example/admin/provider-trust/reload \
    -H "Authorization: Bearer <token>"
{"detail":"A valid Idempotency-Key is required.","code":"invalid"}
```

An agent credential on an owner route:

```console
$ curl -s https://control.example/admin/projects/<project-id>/audit \
    -H "Authorization: Bearer <token>"
{"detail":"This route is for the owner: only the root owner credential or an enrolled person's session may use it.","code":"owner_route_denied"}
```

## OpenAPI

The running service does not publish its OpenAPI document over HTTP. Developers can generate it from
the application object with `app.openapi()`. It declares 400, 401, 403, 404, 409 and 422 on every
route above, with the schema `AdminRefusal`: `detail` and `code`, both required strings. The 409 of
`POST /admin/provider-trust/reload` uses `ProviderTrustReloadRefusal`, which adds the optional
`status`, `reason` and `kept_digest`. The same set is declared everywhere so that one client type
fits all routes; a given route may never return some of them.

## Answers without a code

Some answers are produced before a request reaches an administration route. They have no `code`, so
handle them by status:

| Status | When |
|---|---|
| 400 | The `Host` header is not one the service accepts (plain text, not JSON), or `Content-Length` is wrong. |
| 403 | The request has an `Origin` header (`Browser origins are not accepted.`). |
| 404 | The path is not a route of the service (`Not Found`). |
| 405 | The path exists but not with this method (`Method Not Allowed`). |
| 408 | The request body took too long to arrive. |
| 413 | The request body is too large. |
| 503 | The service is not ready (`Control plane is not ready.`). |

A repeated or too long `Authorization` header is refused at the same point, but like every 401 it has
the code `unauthorized`.

An unexpected failure (500) and an error from a proxy in front of the service also have no `code`.
After a 5xx answer to a write, repeat it with the same `Idempotency-Key`: a write that already
succeeded is not applied twice.
