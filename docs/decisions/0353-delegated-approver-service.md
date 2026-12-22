# ADR 0353: A separate delegated approver, and one read of what may run unattended

## Status

Accepted. No schema change (stays 102) and no migration. Amends
[ADR 0256](0256-live-agents-supervisor-talk-surface.md) (which had no delegated approver) and
[ADR 0122](0122-owner-signed-approval-delegations.md) (who may ask for a delegated approval, and
what that caller may read). Implemented in `tessera_agent.delegated_approver`,
`tessera_control.unattended_authority` and two read routes in
`tessera_control.approval_delegations_api`.

## Upgrade, mixed versions and rollback

- **Restart.** Control first (the new reads), then install and start `tessera-approver.service`.
  Against an older control the approver finds no work list, reports `degraded` and asks for nothing.
- **Rollback.** Stop the approver: every campaign waits for the owner again. Approvals already
  given stand. Its state directory can stay.

## Context

A hosted agent's policy can name an owner-signed delegation, and its proposals then record the
`delegation` route, but nothing acted on that route. The agent may not hold the approve tool, and
the server refuses its principal and its run tree (`self_approval`). A second hosted agent does
not help: all agents of one host share one credential. So a person still approved every campaign.

A separate approver also could not find its work: an agent credential reads only the campaigns it
submitted (audit O-05), so another principal's campaigns are invisible to it.

## Decision

1. **A separate process asks; the server decides.** `tessera-approver.service` has its own system
   user, state directory, credential and run tree. It calls the existing
   `POST /campaigns/{id}/delegated-approval`. `self_approval.py` and `delegated_decisions.py` are
   unchanged: the terms, caps, ceiling and self-approval rule are evaluated there, under the write
   lock, for this caller as for any other. The approver's own filters can only ask for less.
2. **Its own credential.** An enrolled agent credential with `campaign:decide_delegated` and
   `loop:pause` (for the report channel, below), read from `$CREDENTIALS_DIRECTORY/approver-token`
   or an explicit private file. The start is refused (exit 78) for an owner's or a person's
   credential, a missing scope, another project, a secret in the environment, or a credential that
   can also submit campaigns, which is what an agent host's token is.
3. **Its own run tree.** Each process start makes a root run id with 64 random bits; each tick is
   a run below it. Both are sent as `X-Tessera-Agent-Run-Root` and `X-Tessera-Agent-Run`, so a
   loop-submitted campaign can be told apart from the approver.
4. **A narrow work list.** `GET /approval-delegations/{id}/pending-campaigns` needs
   `campaign:decide_delegated`. It lists the campaigns of the delegation's project that wait for a
   first approval: id, revision, spec digest, cap, submit time, whether it is a re-run, and how it
   was routed. It shows no name, spec or submitter, and nothing once the delegation has ended.
   This is a deliberate, limited addition to what such a credential may read; `campaign:read` is
   unchanged.
5. **Only routed campaigns, by default.** A campaign is asked for when the agent host that
   submitted it reported the `delegation` route to this delegation. A report by any other
   principal is ignored. `approve_unrouted: true` adds only campaigns for which no route was
   reported. A campaign its agent's policy routed to the owner or to another delegation is never
   asked for, whatever the setting. Until the submitting host's first report a campaign counts as
   unreported, so with this option on it can be asked for before an owner route arrives.
6. **Re-runs are off by default.** A re-run spends again on work that already ended once, so
   `approve_reruns` is `false` and re-runs wait for the owner. The operator may set it to `true`;
   the delegation's caps apply either way. This filter is the approver's own: the server does not
   refuse a delegated approval because the campaign is a re-run.
7. **Durable, and quiet.** `decisions.jsonl` is append-only and flushed to disk; an `attempt` line
   precedes each request and an `outcome` line follows it. The idempotency key is derived from the
   delegation, campaign, revision and digest, so a repeat after a crash replays the stored answer.
   An escalated or refused campaign is not asked about again until its revision or digest
   changes, the operator runs `recheck`, or, when `ceiling_exceeded` was the only reason, the
   delegation's commitments change. Unclear answers are retried with backoff.
8. **Stops.** A local kill marker, the project kill flag and an owner pause of the approver's name
   each stop it asking. They are read at the start of a tick and again before each request, so at
   most the request already in flight completes. If it cannot read them it asks for nothing more.
9. **Health is an ordinary host report.** It posts `agent.reported` under its own name with
   `kind: delegated_approver`, on change and on a heartbeat (at most 300 s). `state` is the
   operator's signal: `degraded` means something needs a look. `serving` gives, per configured
   delegation, `ok` when its campaigns are being asked for, or the reason they are not. One ended
   delegation, or one campaign refused `self_approval`, makes the state `degraded` while the
   rest is still served. The owner should bind that name to
   its principal, which also makes the credential renewable
   ([ADR 0337](0337-host-bound-agent-credential-renewal.md)).
10. **One read of authority.** `GET /projects/{id}/unattended-authority` (`campaign:read`) returns
    the active delegations and what is left of them, the agents and their reported caps, approver
    health, recent delegated approvals, `may_run_unattended` and `requires_human`. A delegation is
    listed as unattended only when it is effective and a healthy approver serves it. An approver
    counts as healthy only if its principal holds a live credential of this project with the
    decide scope, it is not paused or killed, its last report is recent (three heartbeats, the
    reported heartbeat capped at 300 s), and that report is `ok` or shows at least one delegation
    served. It serves a delegation when its `serving` entry for it is `ok` and its state is `ok`
    or `degraded`; a report without `serving` counts for its delegations only when it is `ok`.
    An agent reader sees other principals' facts as withheld, but does see the conclusions it
    needs to know whether its work will wait: `effective`, `blocked_by` (which can say that the
    ceiling or approval count is used up, without amounts), `approver_healthy`, and the re-run and
    unrouted options in `may_run_unattended`. The name avoids `agent-authority`, which already means execution grants.

## Consequences

- An owner who signs a delegation, routes an agent to it and runs the approver no longer approves
  in-cap campaigns by hand. Stopping the approver or revoking the delegation ends that.
- A run identity is still the caller's claim (ADR 0122). What keeps the approver separate is its
  own principal; that is why sharing the agent host's credential is refused twice.
- **There is no all-or-nothing wave approval.** Campaigns are decided one at a time: when a wave
  crosses the ceiling, those that fit are approved and the rest escalate.
- **An escalation does not wake the agent.** `outside_delegation` is in the approver's 409 answer;
  the server records the `escalated` decision (event `campaign.delegation_escalated`), and the
  submitting agent can read it at `GET /projects/{id}/delegation-escalations`. A supervisor wake
  for it is separate work.
- Host reports carry caps but not the policy's delegation, so the authority read shows the
  delegations an agent's proposals were routed to so far, not what its policy names.

## Tests

`tests/test_delegated_approver.py`.
