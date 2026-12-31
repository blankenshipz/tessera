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

A campaign outside the rule is escalated to the owner.
[Delegation troubleshooting](delegation-troubleshooting.md) lists the reasons and the next step for each.
The service asks about it again only when:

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

## Manage delegations from the command line

`tessera delegations` signs, renews, reads and revokes delegations over the control API.

| Command | Arguments | What it does |
|---|---|---|
| `create` | `--project-id`, `--terms FILE`, `--expires-at` | signs a delegation |
| `list` | `--project-id`, `[--status active\|revoked]`, `[--offset]`, `[--limit]` | a project's delegations |
| `show` | `DELEGATION_ID` | one delegation, its terms and what it has committed |
| `renew` | `DELEGATION_ID`, `--expected-revision`, `--expires-at` | signs a new delegation with the same terms; see [renew a delegation](involvement-levels.md#renew-a-delegation) |
| `revoke` | `DELEGATION_ID`, `--expected-revision` | ends a delegation |
| `pending` | `DELEGATION_ID`, `[--offset]`, `[--limit]` | campaigns waiting for a first approval, as the approver sees them |
| `unattended-authority` | `--project-id` | what the project's agents may do without a person |
| `escalations` | `--project-id`, `[--explain]`, `[--offset]`, `[--limit]` | what the owner was asked to decide; `--explain` adds what each reason means |
| `decisions` | `DELEGATION_ID`, `[--offset]`, `[--limit]` | every decision recorded under a delegation |
| `explain` | `CODE...` or `--list` | what a reason code means and what to do next; local, sends nothing |

Every command except `explain` needs `--owner-header FILE`; `--control-url` defaults to
`http://127.0.0.1:8765`.
`--limit` is 1 to 200 (default 50).

```sh
tessera delegations create --owner-header FILE --project-id P --terms terms.json \
  --expires-at 2027-01-15T00:00:00+00:00
tessera delegations show --owner-header FILE DELEGATION_ID
tessera delegations renew --owner-header FILE DELEGATION_ID --expected-revision N \
  --expires-at 2027-01-15T00:00:00+00:00
tessera delegations revoke --owner-header FILE DELEGATION_ID --expected-revision N
```

`--terms` is a JSON object, or `-` for stdin. `budget_ceiling_cents`, `per_run_cap_cents` and
`allowed_providers` are required; the optional rules are described in
[delegated decisions](campaigns.md#delegated-decisions-adr-0122). `--expires-at` is an ISO-8601 time
with an offset, at most 30 days ahead. Take the revision for `renew` and `revoke`
from `show`.

`create`, `renew` and `revoke` are a person's decisions: the control service refuses an agent or worker
credential. They also accept `--idempotency-key`, `--automation-label` and `--delegation-ref`. Without
a key they use a fresh one and print it on stderr; reuse it only to retry the identical request. The
label and the reference grant nothing.

Output is JSON. The exit code is 0 for a 2xx answer, 1 for a refusal or a transport failure, and 2 for
bad arguments. `explain` exits 1 when it has no specific guidance for a code.

## See what may run unattended

`tessera delegations unattended-authority --project-id P --owner-header FILE`, or
`GET /projects/{id}/unattended-authority` (scope `campaign:read`) returns the active delegations
and what is left of them, the approver's health, recent delegated approvals, and what still needs
a person. Agent and approver states there are what their hosts last reported.

On the approver's own host, the service's `status` and `check` commands print `guidance`: what each
problem means and [what to do next](delegation-troubleshooting.md#the-approver-service).

## Watch it

The service writes `health.json` in its state directory. The probe timer
`tessera-health-check-approver.timer` fails when that file is older than 120 seconds; it needs the
shipped drop-in for the `tessera-approver` user. See
[service health and alerts](operations/health-and-alerts.md).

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

## Project scope isolation and escalation durability (v0.157.0)

- **Project-scoped isolation:** both delegated decision commands load the delegation through the live caller's project-visibility check. Naming a delegation from another project returns `404` (the same as an unknown id) with no writes and no cross-project escalation rows. Delegated experiment and module decisions do the same for a caller enrolled in a project.
- **Escalation durability:** gate escalations deduplicate on the named rule. When recording an escalation fails, control retries a bounded number of times, logs the failure, and includes the additive boolean field `escalation_recorded` in the response so callers never mistake a lost escalation for a recorded one.
