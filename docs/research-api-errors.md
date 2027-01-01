# Research API error responses

This guide is for people and agents that call the research routes of the control API. When one of
these routes refuses a request, the body is JSON with two fields:

```json
{"detail": "Split lock was not found.", "code": "not_found"}
```

- `detail` is prose for a person. Its wording can change.
- `code` is a stable name for a program. Decide on `code` or the HTTP status, never on the prose.

## Which routes

| Area | Routes |
|---|---|
| Modules | `/modules...` |
| Project modules | `/projects/{project_id}/modules...` |
| Experiments | `/experiments`, `/experiments/{experiment_id}`, its `/versions` and `/judge`, `/experiments/versions/...`, and the `/experiment-definitions...` routes |
| Experiment validation | `/experiment-schema`, `/experiments/validate`, `/experiment-definitions/validate` |
| Research data | `/data/...` |
| Gate evidence reads | `GET /gate-evidence/split-locks/{lock_id}` and `GET /gate-evidence/experiment-attempts/{attempt_id}/split-binding` |
| Attempt ledger | `/attempt-programs...` and `/operator/attempt-ledger-refusals...` |
| Fidelity cascades | `/projects/{project_id}/fidelity-cascades...` |
| Series, batch and compute checks | `/projects/{project_id}/campaign-series/...`, `/experience-batches/admit` and `/compute-profiles/validate` under the same project |
| Plan seals | `GET /projects/{project_id}/plan-seals` |

A shared prefix is not enough. `/experiments/{experiment_id}/budget...`, `/conclusions`, `/designs`
and `/export` under the same prefix are older routes and do not follow this page. The same is true
of `/split-locks/...` and `/experiment-attempts/...`.

## Statuses and codes

| Status | `code` | Meaning | What to do |
|---|---|---|---|
| 400 | `invalid`, or a more specific code | The request was refused as invalid, for example a write with no valid `Idempotency-Key` header | Correct the request |
| 401 | `unauthorized` | There is no valid bearer credential | Send a valid credential |
| 403 | `forbidden` | The credential lacks the scope or role for this action | Use a credential that has it, or ask the owner |
| 403 | `owner_route_denied` | The route is for the owner only | Ask the owner; do not retry |
| 403 | `automation_label_not_owner` | A credential that is not the owner's sent `X-Tessera-Automation` or `X-Tessera-Delegation` | Remove the header |
| 404 | `not_found` | The record does not exist, or the caller may not see it, for example because it is in another project | Check the ID and the project |
| 409 | a specific code such as `experiment_digest_stale`, else `conflict` | The request conflicts with the current state | Read the record again, then decide; do not repeat the same request blindly |
| 422 | `invalid_request` | The body, path or query does not match the schema | Compare the request with the OpenAPI schema |

For 422, `detail` is always `Invalid request.`. It does not name the field.

When a request has more than one problem, the first of these decides the answer: a body that is
not valid JSON (422), the credential (401), a missing `Idempotency-Key` on a write that needs one
(400), then a body that does not match the schema (422).

### How the code is chosen

For a refused command, the first of these that applies:

1. the refusal's own code;
2. the `snake_case:` prefix of `detail`, as in `experiment_digest_stale: ...`;
3. the general code for the status: `invalid`, `forbidden`, `not_found` or `conflict`.

Many specific codes are also the prefix of `detail`, but read them from `code`.

## Conflicts with more fields

Two kinds of 409 answer carry extra fields. The first covers two decision codes; in both, nothing
was approved or locked.

**`outside_delegation`** comes from the delegated-decision routes and from
`POST /experiments/versions/{version_id}/lock-commit`. The delegation does not cover the decision:

```json
{
  "detail": "outside_delegation: self_approval; the owner has been asked (nothing was approved or recorded)",
  "code": "outside_delegation",
  "outside_delegation": true,
  "reasons": ["self_approval"],
  "escalated_to": "owner"
}
```

**`lock_escalated`** comes from `lock-commit` only. The owner has to take this lock. The body has
`detail`, `code`, `reasons` and `escalated_to`, but no `outside_delegation` field.

The second kind comes from the [fidelity-cascade routes](multi-fidelity-cascades.md#api-refusals),
where some codes add the candidates or the promotion concerned.

Any other conflict on these routes has only `detail` and `code`. Check `code` before you read
`reasons`.

## Examples

No credential:

```bash
curl -i https://control.example/modules
```

```text
HTTP/1.1 401 Unauthorized

{"detail": "Unauthorized", "code": "unauthorized"}
```

A split lock that does not exist:

```bash
curl -i -H "Authorization: Bearer <token>" \
  https://control.example/gate-evidence/split-locks/no-such-lock
```

```text
HTTP/1.1 404 Not Found

{"detail": "Split lock was not found.", "code": "not_found"}
```

A body with an unknown field:

```bash
curl -i -X POST -H "Authorization: Bearer <token>" \
  -H "Idempotency-Key: example-1" -H "Content-Type: application/json" \
  -d '{"nope": 1}' https://control.example/experiments
```

```text
HTTP/1.1 422 Unprocessable Entity

{"detail": "Invalid request.", "code": "invalid_request"}
```

## In the OpenAPI document

- Every route listed above documents 400, 401, 403, 404 and 422. The schema is `RefusalOut`, or
  `ErrorOut` where a route declares its own entry. Both have the same shape: `detail` and `code`,
  both required strings.
- The statuses are documented for every route, even where a route has no way to answer one of them.
- 409 is documented on the routes that declare their conflicts. The description lists the codes.
- The richer 409 bodies are `DelegationRefusedOut` and `LockEscalatedOut`. Routes that can return
  them document a choice between those and `ErrorOut`.

## Answers without a code

Some answers are produced before a route is chosen, so they have no `code` even when the path is a
research path. Handle them by status:

| Status | When |
|---|---|
| 400 | `Content-Length` is malformed or does not match the body |
| 400 | The `Host` header is not trusted. This body is plain text, not JSON |
| 403 | The request has a browser `Origin` header |
| 404 | The path does not exist (`Not Found`) |
| 405 | The path exists but not for this method (`Method Not Allowed`) |
| 408, 413 | The body took too long to arrive, or is too large |
| 503 | The control plane is not ready |

A repeated or too long `Authorization` header is refused at the same point, but like every 401 it has
the code `unauthorized`.

A 5xx answer is not produced by these routes' refusal handling. Handle it by status and treat `code`
as optional.

Routes outside this page usually answer `{"detail": ...}` only. Some of their refusals do carry a
`code`, such as `owner_route_denied`, so treat the field as optional there.

**Known limitation.** For 422, the OpenAPI document lists FastAPI's `HTTPValidationError` on most
other routes, where `detail` is a list. The actual body is `{"detail": "Invalid request."}`, except
that campaign routes also report the fields.
