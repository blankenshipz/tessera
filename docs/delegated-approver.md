# Delegated approver

By default a person approves every campaign. An owner can instead sign a **delegation**: a written
rule with a budget ceiling, a per-run cap and allowed providers
([ADR 0122](decisions/0122-owner-signed-approval-delegations.md)). Campaigns inside the rule can
then be approved without waiting for a person.

`tessera-approver.service`, new in v0.153.0, is the optional service that **asks** for those
approvals. It decides nothing. The control service checks every request against the delegation and
records the decision.

## Why it is a separate service

The agent that submitted a campaign may not approve it, and neither may anything in its run tree
(`self_approval`). All agents on one host share one credential, so a second hosted agent does not
help. The approver therefore has its own system user, state directory and credential. It refuses to
start with a credential that can submit campaigns.

## What it asks for

| Campaign | Default |
|---|---|
| Routed to this delegation by the agent host that submitted it | asked for |
| A re-run | waits for the owner, unless `approve_reruns` is `true` |
| No route reported yet | waits for the owner, unless `approve_unrouted` is `true` |
| Routed to the owner or to another delegation | never asked for |

A campaign outside the rule is escalated to the owner. The service asks about it again only when:

- its revision or spec changes;
- an operator runs the service's `recheck` command for it (stop the service first); or
- the budget ceiling was the only reason, and the amount committed under the delegation changes.

There is no approval for a whole wave: campaigns are decided one at a time, so part of a
wave can be approved while the rest waits for you.

## Turn it on

This is a summary. The exact commands and the unit file ship in `deploy/remote-agent-platform/`
with v0.153.0: see "The delegated approver" in
[its README](../deploy/remote-agent-platform/README.md).

1. Sign the delegation as a person ([delegated decisions](campaigns.md#delegated-decisions-adr-0122)).
   Name its id in the agent's policy, under `auto_approve`.
2. Enroll a **new** agent credential with `campaign:decide_delegated` and `loop:pause`, and no
   submit scope.
3. Bind the approver's name to that credential's principal, so that no other credential can report
   under it:
   `tessera agent host delegated-approver --principal-id APPROVER_PRINCIPAL_ID --reason "approver"`.
4. Write `/etc/tessera/approver/approver.json` with the project and delegation ids.
5. Create the `tessera-approver` system user. As that user, run the service's `check`, then
   `once --dry-run`, before you enable it.

## See what may run unattended

`GET /projects/{id}/unattended-authority` (scope `campaign:read`) returns the active delegations
and what is left of them, the approver's health, recent delegated approvals, and what still needs
a person. Agent and approver states there are what their hosts last reported.

## Stop it

Any one of these is enough:

- `tessera agent pause delegated-approver`, or the project kill flag;
- the file `/var/lib/tessera-approver/delegated-approver.kill`;
- `systemctl stop tessera-approver.service`;
- revoking the delegation, which ends the authority itself.

At most the request already being sent completes. Approvals already given stand; cancel the
campaign if you do not want it to run.

## A wider scope to know about

From v0.153.0, a credential with `campaign:decide_delegated` can list its project's campaigns that
wait for a first approval, **including those submitted by others**. It sees the id, revision, spec
digest, cap, submit time, route and whether it is a re-run. It does not see the name, spec or
submitter. Review which credentials already hold this scope before you upgrade.
