# 0202 — Owner access is decided by the authenticated principal, never by a self-asserted header

## Status

Accepted. Narrows the approval-trust policy (`approval_trust.py`) and the control API's authentication
dependency. No schema change, no migration and no new credential kind. Delegated-decision markers
(ADR 0038, ADR 0122) and delegation rules are unchanged.

## Context

The server decided "the owner may do this" from two inputs: the stored role, which is `human` for both the
root `local_owner` credential and an enrolled person's `human_session`, and `X-Tessera-Automation`, a label
the caller attaches to itself. `require_decision_actor` refused a bare root owner decision but accepted it as
soon as any label was present, and the API copied the label onto the actor for every credential kind,
including agents.

The root owner token is written to disk by `tessera init`, so any local process that can read that file is
the owner. The header therefore added no assurance: whoever held the token could add it. The planned agent
loop (an open-ended tool-calling loop) must never reach an owner action, whatever text it is given, so the
decision has to rest on the credential the request authenticates with.

## Decision

1. **One route access table.** Every control-API route is classified with one of the agent tool manifest's
   permission words: `read`, `propose`, `decide_delegated`, `owner`, `worker` or `public`
   (`tessera_control.route_access`). The classification is an explicit `declare_routes(router, {...})` next
   to the router that defines the routes; routers whose modules belong to other changes are declared beside
   their `include_router` call in `api.py`. Nothing is derived from path patterns.
   `access_table(app)` returns `{(method, path): permission}` for a built app without starting it, so the
   tool registry reads permissions from it. A route without a declaration is treated as `owner` at request
   time (fail closed) and fails `tests/test_owner_routes_principal.py`.
2. **Owner routes admit owner principals only.** After authentication, `principal()` asks
   `Store.owner_access`: true for the root `local_owner` credential and for a `human_session` that is neither
   an external-agent credential nor a smoke approver. Every other credential (agent, an agent holding a
   reasoning grant, an external-scope agent, a worker, a smoke approver, any loop or run credential) is
   refused on an `owner` route with 403 `{"detail", "code": "owner_route_denied"}` before the handler runs
   and before any body is validated. A worker token, which never authenticates on a control route, gets the
   same coded refusal on owner routes and the plain 401 elsewhere. No request header is consulted.
3. **The header is a label on owner principals only.** A non-owner credential that sends
   `X-Tessera-Automation` or `X-Tessera-Delegation` is refused on every control route with 403
   `{"detail", "code": "automation_label_not_owner"}` instead of being silently labelled, so spoofing is
   visible. On an owner principal the label is recorded and stamps `decision_class` exactly as before
   (`owner_automation_labelled`, or `owner_automation_unverified` for `desktop-owner`). The store also never
   carries a label onto a non-human actor.
4. **Labelled automation: option (ii).** The root owner is admitted on decision routes by principal alone.
   `require_decision_actor` no longer treats "a label is present" as what admits a root owner decision; it
   admits an owner principal or a verified delegated actor and refuses any other credential as defence in
   depth. A root owner decision without a label is recorded as `owner_unlabelled` instead of refused.
   Option (i) (a minted owner-automation credential whose stored label the header must match) was not chosen:
   it adds a credential lifecycle while giving no more assurance than the owner file itself, because whoever
   can read the owner token can mint such a credential.
5. **The module checks stay.** The roughly one hundred per-module `role != "human"` checks and the
   `_require_human`, `_require_owner` and `_require_person` helpers remain as defence in depth behind the
   table. Where a module is stricter than the table (root-owner-only credential issue and people enrolment,
   reasoning admission, which takes a person's session or the root owner token
   (ADR 0163 amendment)), the module's rule still applies.
6. **What an agent run holds.** An agent run (the reasoning supervisor today, the agent loop later) acts with
   an `agent` credential, optionally carrying a reasoning grant (ADR 0155). That credential is never an owner
   principal, so the table refuses it on every `owner` route. The reasoning supervisor reads `GET /me` on its
   existing control endpoint before binding a run and refuses to start (exit 78, `owner_credential_refused`)
   when the configured token is a root owner, a person's session or any human-role credential, and
   (`agent_token_unverified`) when the control plane cannot say who the token is. The loop never reads the
   owner credential file. Every agent-side entry point that drives the control plane with a configured agent
   token runs the same shared start-time check (`tessera_control.agent_credential_guard`, neutral so the
   control package's peer can use it without importing the agent package) on every start, including a
   restart, and refuses an owner credential with exit 78 and a fixed code before any tick, bind or write:
   - the reasoning supervisor's `run` and `report`;
   - the A2A reasoning bridge's `run` and `drain-outbox` (both its profile token and the peer config's
     `control_token_env`); `drain-outbox` first checks the approved profile digest and that the profile's
     `control_url` is the enrolled one (`delivery_profile_changed`), so a changed profile cannot send even
     the `GET /me` elsewhere, and an unset or malformed token is `agent_token_missing` or
     `agent_token_unverified`, never a traceback;
   - the campaign submit runner and the stuck-finding loop (`TESSERA_AGENT_TOKEN_FILE`), before their journal
     or ledger is opened; the stuck loop's recovery commands make no call and need no check;
   - the A2A peer service (`serve` and `drain-outbox`, `control_token_env`), before its store, any
     provenance drain or the listener; its control URL must be explicit and credential-free (TLS unless loopback)
     before the token is sent;
   - the research service's role adapters, each role's agent token on its first control call, before the
     observer, the state lease, MCP children or any write. The service launcher only passes token
     references to its children and is covered by those children's checks.

   The control plane refuses `GET /me` to an enrolled external-agent credential by design. When `/me`
   cannot be read, the check accepts the token's own `GET /external-agent/status` instead, which answers
   only an agent-role credential with an enrolled external-agent scope (`external_agent_caller_attested`);
   a readable `/me` is never overridden by it. The first-call readiness report is read-only and documents
   its exact authenticated reads, so it is not guarded; the `tessera-mcp` owner/agent mode split is a
   separate design question.

## Consequences

- `campaign approve` is `decide_delegated`, not `owner`: a smoke approver's paired approval must still reach
  it. The module still refuses agents there. The other `decide_delegated` routes are the campaign-delegation
  steps (ADR 0038) and the delegated-decision routes (ADR 0122).
- Behaviour changes for callers: an unlabelled root owner decision is now admitted and recorded
  `owner_unlabelled`. An agent or worker that sent the automation header is now refused (it was previously
  ignored for its class). The desktop app's `desktop-owner` label is unchanged and still recorded as
  `owner_automation_unverified`.
- Labels say who claims to stand behind an owner decision; they are not evidence that a person clicked. A
  person's own decision still needs their enrolled `human_session`.
- Tests that asserted a bare owner is refused, or that an unlabelled owner cannot decide, were changed
  deliberately; the change list is in the commit that made it.

## Amendment (2027-01-01): refused writes are audited

Refusing before the handler also skipped the store's denial record, which only commands wrote. The
dependency now records a write it refuses to an authenticated credential as
`privileged.command_denied`, with the method and the route template only. Who is refused, and the
answer, are unchanged. A failure to record, which includes a database that stays locked for a few seconds,
is logged and never changes the refusal. In held state the
record goes to the external held sink. Refused reads are not recorded.
