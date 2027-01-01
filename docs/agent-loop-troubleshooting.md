# Agent loop control: troubleshooting

This guide covers the HTTP routes that pause, stop and question an agent loop, and what to do
when one of them refuses a request. See [delegated approver](delegated-approver.md) for agents
that decide campaigns, and [supervised loop](supervised-loop.md) for running a loop.

## What the routes do

| Route | What it records or returns | Who may call it |
|---|---|---|
| `POST /projects/{project_id}/agent-loop/pause` | Records a request to pause the standing loop | A person, or an agent with `loop:pause` |
| `GET /projects/{project_id}/agent-loop/pauses` | Lists recorded pause requests, newest first | A person, or an agent with `loop:pause` |
| `POST /projects/{project_id}/agent-runs/{run_id}/stop` | Records a request to stop one run | A person, or an agent with `loop:pause` |
| `POST /projects/{project_id}/agent-loop/kill` | Records a kill request for every run of the project | Owner only |
| `POST /projects/{project_id}/agent-loop/kill/clear` | Records that the project kill was cleared | Owner only |
| `POST /projects/{project_id}/agent-runs/{run_id}/questions` | Records a question for the owner | A person, or an agent with `loop:pause` |
| `GET /projects/{project_id}/agent-runs/{run_id}/questions` | Lists the run's questions and whether each was answered | A person, or an agent with `loop:pause` |
| `POST /projects/{project_id}/agent-runs/{run_id}/questions/{question_id}/answer` | Records the owner's answer | Owner only |
| `GET /projects/{project_id}/agent-runs/{run_id}/signals` | Returns the stop, kill and answers recorded for the run, `pause` while its agent is paused, and `involvement_level` ([the level that applies](involvement-levels.md#which-level-applies); `hands_on` if it cannot be read) | A person, or an agent with `loop:pause` |

"Owner only" means the root owner credential or an enrolled person's session. An agent with
`loop:pause` must also send the `X-Agent-Destination` header with the destination it was enrolled
with, and it can only use its own project. A smoke approver credential can use the read routes only.

## What a record does not prove

- A pause, stop or kill is a recorded request. It does not prove that a run saw it or stopped.
  The run's own log records that separately.
- Clearing a kill does not restart any run. A local stop marker on the machine running the loop
  is removed separately.
- A question is not an approval request, and an answer is never a grant or an approval.
- The control service does not check that a `run_id` names a real run. A mistyped id is recorded
  as given, and the intended run will not see the request.

## Request rules

- `reason` (pause, stop, kill, clear): 1 to 200 characters, not blank.
- `question` and `answer`: 1 to 8000 characters, not blank.
- `options` (optional, on a question): at most 8 entries, each 1 to 8000 characters.
- `run_id` and `question_id`: 1 to 128 letters, digits, `_`, `.`, `:` or `-`.
- `offset` and `limit` (listing pauses): `offset` is 0 or more; `limit` is 1 to 200.
- Unknown body fields are refused.

### Idempotency-Key

Every `POST` route needs an `Idempotency-Key` header of 1 to 128 characters. Keys are kept per
caller and per route path.

- **Same key, same body:** returns the original response and records nothing new. This is the safe
  way to retry after a timeout. Access is checked again on each retry.
- **Same key, different body:** refused with `idempotency_key_reused`.
- **New key:** a new request. Pause, stop, kill and clear are recorded again. A repeated
  `question_id` or a second answer is refused.

A refused request does not use up its key, so you can correct the request and keep the key.

## Error responses

Refusals from these routes have three fields:

```json
{
  "detail": "That question was already answered.",
  "code": "question_already_answered",
  "guidance": "Read the recorded answer in the run's signals. If more is needed, have the run ask a new question."
}
```

- `detail` is the short reason.
- `code` is stable. Use it in programs instead of matching text.
- `guidance` is a fixed next step for the code. It never repeats what you sent.

Some requests are refused before they reach these routes, for example a body that is too large, a
browser request with an `Origin` header, or a service that is not ready. Those responses, and
unexpected server errors, may have no `code` or `guidance`.

### Codes

| Code | HTTP status | Meaning | What to do |
|---|---|---|---|
| `unauthorized` | 401 | The bearer token is missing, malformed, expired, revoked or for another audience. | Send a current control credential as a Bearer token in the Authorization header. If it has expired or was revoked, ask the project owner for a new one. |
| `idempotency_key_required` | 400 | The Idempotency-Key header is missing, blank or longer than 128 characters. | Send an Idempotency-Key header of 1 to 128 characters. Use a new key for each new request and the same key only to retry that request. |
| `automation_label_invalid` | 400 | The X-Tessera-Automation header is empty, too long or otherwise not a valid label. | Send a non-empty X-Tessera-Automation label of at most 128 characters, or remove the header. |
| `automation_label_required` | 400 | X-Tessera-Delegation was sent without X-Tessera-Automation. | Send X-Tessera-Automation together with X-Tessera-Delegation, or remove both headers. |
| `delegation_label_invalid` | 400 | The X-Tessera-Delegation header is empty, too long or otherwise not a valid label. | Send a non-empty X-Tessera-Delegation label of at most 128 characters, or remove the header. |
| `invalid` | 400 | The request was refused for a reason without its own code. | Read the detail, correct the request and send it again. |
| `owner_route_denied` | 403 | The route is for the owner, and this credential is not an owner credential. | Ask the project owner to do this with the owner credential or an enrolled person's session. Agent and worker credentials cannot be given access to this route. |
| `automation_label_not_owner` | 403 | A credential that is not an owner credential sent an automation or delegation label. | Remove the X-Tessera-Automation and X-Tessera-Delegation headers. They only label requests made with an owner credential. |
| `smoke_grant_approval_only` | 403 | A smoke approver credential tried to record something on a loop control route. | Use an owner credential, or an agent credential enrolled with the loop:pause action. A smoke approver credential can only read and approve its paired campaign. |
| `agent_not_enrolled` | 403 | The agent credential has no external-agent enrollment. | Ask the project owner to issue an agent credential enrolled with the loop:pause action. |
| `agent_destination_mismatch` | 403 | The X-Agent-Destination header is missing or differs from the enrolled destination. | Send the X-Agent-Destination header with exactly the destination this credential was enrolled with. |
| `loop_scope_required` | 403 | The agent credential is enrolled without the loop:pause action. | Ask the project owner for an agent credential whose enrollment includes the loop:pause action. |
| `loop_role_not_allowed` | 403 | The credential belongs to neither a person nor an agent. | Use a person's credential, or an agent credential enrolled with the loop:pause action. |
| `owner_required` | 403 | The action needs a person's credential. | Ask the project owner to do this with their own credential. |
| `credential_not_active` | 403 | The credential expired or was revoked while the request was being handled. | Get a current credential from the project owner, then send the request again. |
| `control_state_held` | 403 | The control state was restored from a backup and is held, so nothing can be recorded. | Do not keep retrying. Ask the operator which control service is active and use that one; a held service only answers reads. |
| `forbidden` | 403 | The credential may not do this, for a reason without its own code. | Read the detail, then ask the project owner which credential may do this. |
| `project_not_found` | 404 | The project does not exist or this credential cannot see it. | Check the project id and that the credential belongs to that project. A project of another organization is also reported as not found. |
| `question_not_found` | 404 | The run has no recorded question with that id. | List the questions of the run and use a question_id from that list with the same run id. |
| `not_found` | 404 | Something the request names was not found, for a reason without its own code. | Check the ids in the request and that the credential can see them. |
| `idempotency_key_reused` | 409 | The same Idempotency-Key was already used on this route with a different body. | Use a new Idempotency-Key for a new request. To retry the earlier request, send its original body unchanged. |
| `question_id_exists` | 409 | The run already has a question with that question_id. | List the questions of the run to see the recorded one. To ask something else, choose a new question_id. |
| `question_already_answered` | 409 | The question already has a recorded answer, which cannot be replaced. | Read the recorded answer in the run's signals. If more is needed, have the run ask a new question. |
| `conflict` | 409 | The request conflicts with recorded state, for a reason without its own code. | Read the current state, then decide whether the request is still needed. |
| `invalid_request` | 422 | The body, an id in the path or a query parameter does not match the route's schema. | Check the field names, lengths, ids and query limits against the request rules in the agent loop troubleshooting guide. The response does not say which field was wrong. |

## Common situations

**A run did not stop after a stop or kill.** Read the run's signals. If the request is there, it was
recorded, and the run has not acted on it or cannot reach the control service. Check the run where
it is running. If it is missing, check the project id and run id you used.

**A kill still shows after you cleared it.** Signals show the latest kill or clear. If a kill is
shown, another one was recorded after your clear.

**An agent gets 403 on pause.** Look at the code: `loop_scope_required` and `agent_not_enrolled`
need a different credential, while `agent_destination_mismatch` needs the right header.

**A request timed out.** Send it again with the same `Idempotency-Key` and the same body.
