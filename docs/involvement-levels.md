# Involvement levels

The involvement level says how much a project may decide without you. You set it; agents work within
it. It chooses between waiting for you and using a delegation you already signed. **It never grants
anything by itself.**

You read and set levels, and use the [owner inbox](owner-inbox.md), through the API and the command
line. The desktop, web and mobile clients do not show them yet: their views exist in the source but
are not mounted.

## The three levels

| Level | Who decides |
|---|---|
| `hands_on` | You decide everything. |
| `escalation` | A signed [approval delegation](delegated-approver.md) decides what its terms cover. The rest comes to your inbox. |
| `autonomous` | The same, and also amendments to locked experiments if the signed terms allow them. |

The [owner inbox page](owner-inbox.md#set-a-level) has the exact table per kind of decision.

## Which level applies

A level can be set on the project, on one campaign and on one agent.

1. **The lowest level that is set wins.** A campaign or agent setting can make the project stricter,
   never looser. To let one agent do more than the others, raise the project and set the others lower.
2. **With nothing set**, the effective level is `escalation` while the project has a usable
   delegation, otherwise `hands_on`. Delegations then decide exactly what their signed terms cover.
3. **A level above `hands_on` needs a usable delegation.** Without one, `hands_on` applies.

Control works this out again for each delegated decision, in the same transaction. A level you lower
therefore applies to the next decision, also in the middle of a run. Work that is already approved
keeps running; cancel it separately if you want it to stop.

## Read and set a level

Only your own session can set a level, up or down. Agents, workers and delegates get 403.

```bash
python -m tessera_control.owner_inbox_cli involvement PROJECT_ID \
  --owner-header STATE_DIR/owner.header

python -m tessera_control.owner_inbox_cli set-involvement PROJECT_ID \
  --level escalation --reason "Delegation signed for the sweep" \
  --owner-header STATE_DIR/owner.header
```

Add `--campaign-id ID` or `--agent NAME` for one campaign or agent.

| Route | Use |
|---|---|
| `GET /projects/{project_id}/involvement` | Read. Optional `campaign_id` and `agent` include those settings. |
| `POST /projects/{project_id}/involvement` | Set. Needs an `Idempotency-Key` header. |

```json
{
  "level": "hands_on",
  "scope_kind": "agent",
  "scope_id": "chem-researcher",
  "reason": "Review its first week by hand",
  "expected_revision": 0
}
```

`scope_kind` is `project` unless you send another. `expected_revision` is optional: it refuses the
change if someone set that scope since you read it, and is 0 while the scope is unset.

In the answer to a read, `configured_level` is what you set, `effective_level` is what applies,
`set_by_scope` says which setting won, and `downgrades` says why the effective level is lower.

## When a level is lowered for safety

If something a level depends on is missing or unreadable, delegated decisions stop and the requests
wait for you.

| Reason | Meaning | What to do |
|---|---|---|
| `no_valid_delegation` | The delegation is missing, expired or revoked, or its signer lost access. | Sign or [renew](#renew-a-delegation) one. |
| `creator_credential_changed` | The signer's credential changed after signing. | Sign or renew with the current credential. |
| `delegation_budget_reached` | The ceiling, the approval count or the launch plan is used up. New spend is refused; reads and free work continue. | Sign a new delegation if you want more spending. |
| `involvement_unknown` | The level or the delegation cannot be read. | Check control's log; decide by hand until it is fixed. |

## What no level changes

These rules do not read the level, so they hold at all three:

- **Sealed data:** agents cannot read the sealed scorer or a sealed holdout.
- **Plan enforcement:** a plan term that the platform cannot enforce is refused.
- **No self-approval:** nobody approves work that they or their own run tree submitted.
- **Budget and policy caps:** one cent over a cap is refused, and so is a ledger that cannot be read.
- **Always a person:** setting a level, signing, renewing or revoking a delegation, and raising a cap.
- **Kill, stop and pause:** no new model or tool call starts once the signal is seen.
- **Restore hold:** after a restore every decision is refused, yours included, until the hold ends.
- **No live orders:** Tessera has no route, tool or rule that places, changes or approves a live order.

## Renew a delegation

A delegation lasts at most 30 days. To continue with the same terms, sign it again:

```bash
tessera delegations renew DELEGATION_ID --expected-revision 1 \
  --expires-at 2027-01-20T12:00:00Z --owner-header STATE_DIR/owner.header
```

- This creates a new delegation in your name, for at most 30 days from now. Only a person can renew,
  and a revoked delegation cannot be renewed.
- It starts with its **full ceiling and counts**. The old one still works until it expires or you
  revoke it, so revoke it if you do not want both.

## Trading data builds

By default you decide every [trading data proposal](trading-data-decisions.md). A delegation can carry
an optional `trading_data_rule` that lets an enrolled agent with the `data:decide_delegated` scope run
proposed builds. The rule is a list of what is allowed; everything else waits for you.

```json
"trading_data_rule": {
  "kinds": ["build"],
  "connectors": ["trading.secmaster.edgar"],
  "max_bytes": 500000000,
  "max_cost_cents": 0,
  "policy_digests": ["<digest of an approved final-return policy>"]
}
```

| Field | Limits |
|---|---|
| `kinds` | Only `build` can be named. |
| `connectors` | Every connector the build fetches from must be listed. |
| `max_bytes` | The most one build may download. The proposal must declare its own limit within this. |
| `max_cost_cents` | The most one build may cost, by its connectors' declared costs. |
| `policy_digests` | The final-return policy in force must be one of these. |

**Policy approvals and identity resolutions are always yours**, because they change how later data is
read. An unknown kind of proposal, such as anything about orders, is refused, not escalated.

The control database and the security master are separate stores, so a delegated build has three steps:

1. **Intent:** control checks the rule, the level, the caps and self-approval, and records the decision.
2. **Apply:** the security master runs the build under that decision's ID, at most once.
3. **Reconcile:** if a crash came between them, the agent's repeated request or your
   `POST /trading/data/secmaster/delegated-decisions/reconcile` finishes or reports it. Nothing runs
   this on a schedule. A build that stopped part way is reported as `unknown` and never run again.
   Neither is a decision that control has as settled but the security master no longer shows.

## Several agents at once

- Agents on one host run independently. A long run of one does not hold up the others' messages,
  reports or stops, and caps hold across runs that work at the same time.
- Each agent can have its own level, so you can keep a new one at `hands_on` beside trusted ones.
  An agent setting applies to the credential the agent reports under. Agents on one host normally
  share one credential, and then each of them gets the lowest level set for any of them. To give
  agents different levels, give each its own credential.
- A profile can name [module manifests](hosted-agents.md#module-manifests), which describe the
  read-only tools of a research module. An agent gets only the tools its profile also lists. The
  standard control plane does not let hosted agents call the Trading tools yet.
