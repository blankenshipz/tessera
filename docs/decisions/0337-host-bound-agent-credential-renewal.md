# ADR 0337: The owner renews a host-bound agent credential in place

## Status

Accepted. No schema change (still schema 98) and no migration. Extends the owner's worker
credential renewal (`POST /credentials/{credential_id}/renew`) to one more credential kind. The
binding is [ADR 0256](0256-live-agents-supervisor-talk-surface.md)'s; the own-campaign rule is
[ADR 0281](0281-agents-operate-their-own-campaigns.md)'s; neither changes.

## Upgrade, mixed versions and rollback

- **Restart.** Control only. Optionally install `deploy/systemd/tessera-renew-agents.service`
  and `.timer` on the control host.
- **Rollback.** Restart the previous control. An agent credential renewed past its issue + 24
  hours then no longer authenticates (the previous control anchors an agent's 24-hour window at
  issue only); enroll a new one and rebind it. The renewal rows stay, unread.

## Context

An agent credential is issued for at most 24 hours, and the renewal route accepted only
`kind='worker'`. The always-on agent host (`tessera-agents.service`) reads its token once at
start, so after a day it reports `control_unreachable` until an operator enrolls a new
credential. Every enrollment mints a new principal, which then fails `_own()`
(`agent_campaign_ops.py`) on every campaign the old principal submitted: `_follow_campaigns`
cannot read them, their proposals stay live (fail closed), and the default
`max_live_campaigns: 1` refuses every new submission. The name also needs a manual
`tessera agent host` rebind. An on-platform agent is therefore a sub-24-hour demo.

## Decision

1. **Who is renewable.** The owner-only renew route renews, besides a worker credential, an
   agent credential (`kind='agent'`, audience `control`) only when, at renewal time, its
   principal is the host the owner bound to some live agent's name in the credential's own
   project: the latest `agent.host_bound` event for that name names the principal
   (`store._bound_agent_host`). Holding a name only by reporting first is not a binding. A
   released name (`--release`) or a name reassigned to another principal makes the credential
   unrenewable (403). A `human_session` or `local_owner` credential stays not found (404).
   The check runs inside the command transaction and again on an idempotent replay.
2. **What renewal changes.** Only `credentials.expires_at`: the principal, credential id, token
   hash, scopes (`external_agent_scopes`) and parent are unchanged, so the host keeps its
   campaigns, its binding and its token file.
3. **Bounds, the same as a worker's.** The new expiry is after now and at most 24 hours from
   now, later than the current expiry, not after the parent credential's expiry, and not after
   issue + seven days (`MAX_WORKER_CREDENTIAL_LIFETIME`, the `not_after`); then the operator
   enrolls a new credential and rebinds the name. A revoked or already-expired credential is
   never revived (403). Only the local root owner may renew; the route is `owner` tier, so an
   agent, worker or loop credential is refused `owner_route_denied` before the handler.
4. **Use time.** As for a worker: the latest `worker_credential_renewals` row for the credential
   must carry its current `expires_at`, and the 24-hour window starts at that renewal; an agent
   credential never authenticates past issue + seven days, however `expires_at` was written.
   A binding released after a renewal does not revoke the credential; it only stops the next
   renewal. Revoke it to end it sooner.
5. **Record.** The renewal is one `worker_credential_renewals` row (the table is reused: id,
   credential, renewed at, new expiry, renewing owner; immutable) and one `credential.renewed`
   operator audit event with `kind: agent`, written with the idempotency record in one
   transaction, ids and times only.
6. **Operation.** `tessera agent renew-host AGENT` reads the bound principal from the agent's
   status, finds its unrevoked agent credential in the owner's credential list and renews it
   (default 24 hours). It prints the agent, principal id, credential id and new expiry; it never
   reads, sends or prints the agent's token. The example
   `deploy/systemd/tessera-renew-agents.timer` starts `tessera-renew-agents.service` every 8
   hours; the owner header reaches it only through `LoadCredential=`.

Safety invariant: no credential gains a scope, a project, an audience or a life beyond seven days
from issue; no unbound agent principal, person or owner credential is renewed here; worker
renewal is unchanged.

## Limitations

- After seven days the host still needs a new credential, a new principal and a rebind, and the
  new principal does not own the old principal's campaigns. Carrying ownership across a
  re-enrollment is a separate decision.
- The timer needs the local owner's header on the control host.

## Tests

`tests/test_agent_credential_renewal.py`: a bound host renews in place (same principal,
credential and token, at most 24 hours ahead, authenticating past issue + 24 hours) and then
reads watch facts, pauses, resumes and cancels the campaign it submitted before the renewal,
while a re-enrolled principal cannot; never bound, released and reassigned credentials are
refused; revoked and expired ones are not revived; more than 24 hours, a non-extending expiry
and past issue + seven days are refused; an agent credential gets `owner_route_denied`; person
and owner credentials are not found; `tessera agent renew-host` renews the bound credential and
prints no token.
