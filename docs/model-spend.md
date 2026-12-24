# Model spend budget (operator page)

Contract: [ADR 0090](decisions/0090-model-spend-ledger.md). Model-call spend (the reasoning
runtime's calls to an enrolled model destination) is a budget of its own: separate from campaign
compute, program, Salad and authority-grant budgets. Nothing here has been run against a live
model; costs are computed from the operator-pinned prices and are estimates, not invoices.

## Set limits (a person)

Nothing is spent until a person sets limits. Per project and destination (`*` is the project
default; a destination's own row wins):

```
PUT /model-spend/limits
{"project_id": "<project>", "provider_id": "anthropic", "per_call_cents": 5, "daily_cents": 100}
```

Human credential only; each change bumps the row's revision and records a `model_spend.limits_set`
event. A limit row for a destination that is not billed (an included-OAuth OpenAI destination) has no
effect: only billed destinations, today the Anthropic Messages API, go through the ledger. A per-call cap is checked against each call's worst case (input tokens at the input price
plus the output cap at the output price); the daily cap (UTC day) against settled spend plus open
reservations plus that worst case.

## Read the limits (a person or the reasoning service)

```
GET /model-spend/limits?project_id=<project>
```

Read only. Who may call it: a human, or an enrolled agent whose scope includes `model_spend:record`
(the reasoning manager credential, which already spends under these caps) or `model_spend:read`; a
worker is refused (403), as is an agent without either scope. It is scoped to the caller's own
organization and the named project (another organization's or project's id is a 404). The answer is
the caps and nothing else, with no totals, calls or reservations (use `GET /model-spend` for those):

```
{"project_id": "<project>", "limits": [{"provider_id": "anthropic", "revision": 3, ...caps}]}
```

`provider_id` `*` is the project default. `PUT /model-spend/limits` stays human only and is the only
way to change a limit. The first-call readiness check uses this route with the service's own
credential ([ADR 0162](decisions/0162-first-call-db-free-readiness.md)).

## Scopes

- `model_spend:record`: the reasoning manager credential. It reserves, settles and releases. Nothing
  else. Only the agent principal that reserved a call can settle or release it: any other agent, in
  the same project or not, gets the 404 of an unknown call, and the reservation stays open.
- `model_spend:read`: agents and MCP. Read totals only.

## Read totals

`GET /model-spend?project_id=<project>&days=7`, or the read-only MCP tool `tessera_model_spend`
(registered when the credential's live scopes include `model_spend:read`, or with
`--model-spend-tools`). It returns the project's limits, today's settled and reserved cents and call
count, the last `days` by day, totals by destination and the open reservations. It cannot change a
limit.

`open_reservations` lists at most the oldest 100. `open_reservation_count` is how many are open in the
project, and `open_reservations_truncated` is true when the list leaves some out. Resolve the listed
ones and read again to see the next.

## Resolve an open reservation (a person)

An uncertain call (a transport failure or timeout, where the provider may or may not have accepted the
request) keeps its reservation open at the worst case, so it over-counts today's spend. It appears under
`open_reservations` in `GET /model-spend` (run, sequence, destination, model, worst case, day). Check
the provider's own usage view, then resolve it:

```
POST /model-spend/reservations/<call_id>/resolution
{"outcome": "not_sent", "reason": "provider usage view shows no request at that time"}
{"outcome": "spent", "actual_cents": 1.2, "reason": "usage view shows the call, 1.2 cents"}
```

`not_sent` releases the reservation (cost zero, resolution `person_released`); `spent` settles it at
`actual_cents`, which is required (resolution `person_settled`). `reason` is 1 to 500 characters. A
person's session credential is required: an agent credential, including the reasoning manager's, gets
403. The route is idempotent, refuses a call that is already settled or released, and records a
`model_spend.resolved` event with who, outcome, cents and reason. The operator-enabled MCP tool
`tessera_resolve_model_spend_reservation` (flag `--model-spend-resolve-tool`) calls the same route; the
API still requires a person.

## When a supervisor's credential is replaced

Enrolling a new agent credential always creates a new principal, also for the same service, project
and destination. The supervisor then runs as a different agent: it cannot settle or release the calls
its predecessor reserved (404), and their reservations keep counting at their worst case against the
UTC day they were reserved on and against the grant that pays for them. The control plane does not
hand them over and does not expire them. A person resolves each one as above, whatever became of the
credential that reserved it.

Before replacing a credential, stop the supervisor and let its calls settle. Afterwards, read
`GET /model-spend`, check each old open call in the provider's usage view and resolve it. Until then
the new supervisor cannot take over that run and sequence either: repeating the predecessor's open
reservation is a 409. The list does not name the agent that reserved a call, so tell old calls by their
run and day; do not resolve a call a working supervisor may still settle.

Renewing a credential in place, which only a live agent's bound host can do and for at most seven days
from issue ([ADR 0337](decisions/0337-host-bound-agent-credential-renewal.md)), keeps the principal, so
its open calls stay its own.

## Repeating a reservation

A run and sequence name one call. Under a new idempotency key:

- An exact repeat by the agent that holds the open reservation returns the stored reservation.
- A different worst case (larger or smaller), a different, added or omitted grant, another model or
  another agent is a 409. Nothing changes: only the stored amount and grant were checked.
- An exact repeat of a settled call, whether the agent or a person settled it, is `allowed: false`
  with code `model_spend_already_settled` and the stored call's fields. Its money is spent, so a
  further model call needs a new sequence.
- A released call was not sent, so it may be reserved again, by any recording agent of the project
  and at another worst case or grant. That is a new call (next `attempt`, new `call_id`) and passes
  every cap and grant check afresh.

The same idempotency key with the same request always replays the first answer, even after the call was
settled or released, so a replayed `allowed: true` says what was decided then, not that the reservation
is still open. Send one model call per reservation.

## A grant pays for its calls

A reasoning call names the agent authority grant that authorizes it. The reservation is refused
(`grant_budget_exceeded`, with the remaining budget; or `grant_not_active` for a revoked or expired
grant) when the grant cannot cover the call's worst case, with no ledger row and nothing sent. The
grant's remaining budget is its budget minus its execution and delegation holds minus the model spend
of the calls it paid for (an open reservation counts its worst case, a settled call its settled amount,
a released call nothing), so settling, releasing and a person's resolution change it with the ledger
row itself. See [ADR 0142](decisions/0142-grant-budget-debited-by-model-spend.md).

## A reasoning-only grant (no experiment needed)

An execution grant needs a running experiment to bind to. For the agent loop's own model calls
(critiques, research and review jobs, MCP steering) a person, or the owner token with an automation
label, issues a reasoning-kind grant instead ([ADR 0155](decisions/0155-reasoning-only-grant.md)):
actions `["model:call"]` only, no bindings, its own budget of at least 1 cent and an expiry of at most
24 hours. Issuance is refused (`model_spend_not_configured`) when the project has no limit for the
provider. The debit above applies unchanged, and a reservation for a different provider or model than
the grant names is refused (`grant_scope_mismatch`). The grant limits spending and authority only; the
egress to the model host is enforced by the model destination and the egress allowlist, not by the
grant. It cannot consume, delegate or launch anything.

## What happens when

| Situation | Result |
| --- | --- |
| Worst case over the per-call cap or what remains of today's cap | Refused before the call (`model_spend_cap_exceeded`, with the cap that failed); same model, nothing sent. |
| No limit for the destination or `*` | Refused (`model_spend_not_configured`). |
| A person then sets or raises a limit, or the UTC day rolls over | The next call is evaluated again: the supervisor uses a fresh reservation sequence after a refusal, because the control plane replays its answer for the same idempotency key. |
| Control plane unreachable, scope missing, answer malformed | The call is not made; the run backs off or halts. Fail closed. |
| API definitely refused the request (cap, rate limit, quota, egress) | The reservation is released; cost zero. |
| Outcome unknown (transport failure, timeout) | The reservation stays open at its worst case until a person resolves it (above). It over-counts, never hides spend. The run's `report` then shows it as resolved (the supervisor reads `GET /model-spend/reservations/{call_id}?run_id=...`, which answers an agent only for a call of its own run, and shows the amount a person recorded when they settled it); the run itself stays ended. |
| The answer to a reserve or settle was lost | The same request is retried with the same key (a hash of run, sequence and operation) and returns the stored result. |
| Another agent settles or releases the call | 404; the reservation stays open and keeps counting. |
| Calls to an unbilled destination | Not in the ledger or the totals; their cost stays on their receipts. |
| Success | The computed cost is settled and written on the call's receipt as `spend_ledger`. |

The model is never changed to a cheaper one because of any of these; a cheaper model is a new,
separately admitted profile. The supervisor's own journal caps stay on as defence in depth.

## Upgrading

Upgrade the control plane before the reasoning supervisor. The report refresh reads
`GET /model-spend/reservations/{call_id}?run_id=...`: a supervisor older than the run-scoped route
sends no `run_id`, gets a 422, and its report keeps the reservation rows it had (the refresh never
fails a run). Neither side needs to be upgraded at the same moment, but a person-resolved reservation
shows as resolved in the report only once both are current.
