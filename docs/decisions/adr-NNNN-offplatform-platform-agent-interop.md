# NNNN — Off-platform agents and hosted agents: seats, steering, waiting and approval

## Status

Number: unassigned (the integrator assigns it at merge). Accepted. No schema change (stays 102),
no migration, no new route, tool or scope. Builds on
[ADR 0122](0122-owner-signed-approval-delegations.md),
[ADR 0201](0201-agent-tool-registry.md), [ADR 0202](0202-owner-access-from-principal.md),
[ADR 0203](0203-agent-loop-runtime.md) and
[ADR 0256](0256-live-agents-supervisor-talk-surface.md). The full contract is
[Off-platform agents working with hosted agents](../offplatform-agent-interop.md).

Release note: "Documented and tested the contract between off-platform agents (MCP and A2A
clients) and hosted agents: seats, steering, waiting, approval, sealed data and retries. No
behavior change."

## Context

An agent running outside Tessera can already reach the platform over MCP and A2A, and the
platform hosts agents of its own, but nothing said how the two may work together. Reading the
code settled five points:

1. Every talk route is an owner route. An agent credential is refused `owner_route_denied`, so an
   off-platform agent steers a hosted agent only through a person's credential.
2. A2A exchanges closed reference envelopes under a zero-budget, status-only grant. Nothing
   connects an A2A task to a hosted agent's inbox.
3. Nothing is pushed: no webhook, no server notification, no stream, no long-poll.
4. An agent credential reads only campaigns it submitted, so it cannot read a hosted agent's
   campaign, receipt or outputs.
5. A hosted agent submits from a run tree. The MCP adapter declares no run lineage, so an
   approver using it is refused `self_approval_undeterminable` for every hosted campaign, inside
   a delegation or not.

## Decision

1. **Three seats.** An owner seat (a person's credential, talk tools only), a peer seat (the
   agent's own credential) and an approver seat (`campaign:decide_delegated`). S1: the owner seat
   is talk-only. S2: the agent's sandbox cannot read the owner-seat token. S3: a peer seat has no
   `loop:pause`, and the owner binds agent names first. S4: proposer, approver and agent host are
   three principals.
2. **A2A is discovery and reference exchange.** The agent card advertises no hosted-agent skill.
3. **Steering is the talk surface on the owner seat.** A message is data, never a grant. Because
   the record names the person, every message starts with a provenance line naming the client,
   model and session.
4. **One writer per run.** The hosted loop alone writes its run. The off-platform side does not
   stack messages, answers a question through its run, never acts on the hosted agent's
   campaigns, and keeps one controller per agent.
5. **Waiting follows a cursor.** One cheap status probe, a 15 second floor, backoff to 300
   seconds, a deadline chosen in advance, and the platform's own campaign wake instead of a
   client loop (W1 to W6).
6. **Approval.** An off-platform agent never approves beyond bounds a person signed and never
   approves its own work. It relays the campaign id, digest, cap and refusal code to the person
   unparaphrased. An MCP approver seat serves only campaigns submitted outside a hosted run.
7. **Results on the owner seat are host-reported.** Verified results of another principal's
   campaign come from a person.
8. **Sealed data.** Nothing sealed travels inward, a holdout score is terminal evidence, nobody
   asks a hosted agent for a sealed scope, codes are relayed rather than guessed at, and the
   owner seat has no bulk result reads (H1 to H5).
9. **Refusal or unknown.** A refusal is final. An unknown is resent, identical, with the
   persisted key, after reading state. State that cannot be read is reported "unknown".

## Consequences

- An off-platform agent on the owner seat acts with a person's name on the record. The provenance
  line is caller-attested; nothing verifies it.
- S2 is a guarantee of the deployment, not of the platform. An agent that reads the token holds
  the person's full authority.
- A hosted agent's campaigns are approved by a person, or by an approver service with its own
  principal and declared run tree. An off-platform MCP approver cannot replace either.
- W6 (no model turn per probe) cannot be enforced.

## Rejected alternatives

- **Opening the message route to an agent scope.** An agent credential would then write
  `agent.owner_message`. It needs its own event type and scope first.
- **An A2A-to-inbox bridge.** The same authority problem, and free text in an envelope that is
  closed on purpose.
- **A long-poll route.** It holds a worker thread per waiter on a synchronous SQLite service.
- **A `tessera_agent_wait` MCP tool now.** Sound, but it changes the pinned tool registry while
  other changes to it are in flight.
- **Sending run lineage from the MCP adapter.** It would admit the approver by a claim the client
  makes about itself. That is an authority change, not glue.

## Open items

Agent-attributed steering; a bounded wait tool; MCP tools for the unattended-authority and
pending-campaign reads; an owner-signed read disclosure for another principal's results; a
hosted-agent A2A skill, after agent-attributed steering; push delivery.

## Tests

`tests/test_offplatform_platform_agent_interop.py`, with its harness in
`tests/offplatform_interop_support.py`. The optional SDKs are skipped when absent unless
`TESSERA_REQUIRE_INTEROP_SDKS=1`, which makes a missing one a failure.
