# Involvement levels

The involvement level says how much a project may decide without you. You set it; agents work within
it. It chooses between waiting for you and using a delegation you already signed. **It never grants
anything by itself.**

You read and set levels, and use the [owner inbox](owner-inbox.md), in **Inbox & involvement** in the
[desktop, web and mobile clients](#in-the-desktop-web-and-mobile-clients), on the command line or
through the [API](#read-and-set-a-level).

To try the inbox with a real agent host first, follow
[your first agent with owner inbox guardrails](first-agent-with-owner-inbox.md).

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

**What a hosted agent's run is told.** A hosted run is told the level that applies to it: the lowest of
the project's and of the agents that share its credential. It comes with the run's signals
(`involvement_level`), which the host reads before each model and tool call, and
`describe_capabilities` shows it. A campaign's own setting is not in it, since it applies to that
campaign's decisions only. If the level cannot be read, the run is told `hands_on`. Being told a level
allows nothing: control decides each request as described above.

The run's [start-up brief](agent-memory.md#start-up-brief-and-context-budget) still shows `hands_on` whatever you set,
because it reads the level through a route that only a person may use. `describe_capabilities` has the
level that applies.

## In the desktop, web and mobile clients

**Inbox & involvement** shows what waits for your decision and, below it, the involvement level.

| Client | Where |
|---|---|
| Desktop | **Inbox & involvement** in the workspace navigation, or the button under the project title |
| Remote Web | The same. On a small screen, also **Inbox** in the top bar |
| Mobile | The **Inbox** tab, or the **Inbox & involvement** card in a project's workspace |

The inbox opens without a project and then lists every project. With a project selected it lists that
project, unless you choose **Every project, and items of no project**. A level always needs a project.

**The badge**, such as "3 waiting", is on the navigation entry, or on the card on mobile. The top bar
of Remote Web on a small screen and the tab on mobile show the number alone. It counts the
undecided items of the selected project, or of every project while none is selected.

- Items marked as seen still count. Snoozed items do not.
- "3+ waiting" means that part of the inbox could not be read, so there may be more.
- No badge means that nothing waits or that the count could not be read. Open the inbox to be sure.

On desktop and Remote Web the button under the project title shows the project's effective level and
the same count, for example "Involvement: Escalation · 3 waiting". On Mobile the
project's level is only inside the view and on the card named below. All three show each agent's own level in
[the agents view](hosted-agents.md#what-the-clients-show). The
[**Autonomy & guardrails** card](hosted-agents.md#the-autonomy--guardrails-card) at the top of that view shows the
project's level beside its agents, open escalations and active external MCP grants.

At the top of the project's **Experiments** view on desktop and Remote Web, and of its workspace on mobile, the
[**Project at a glance** strip](web-interface.md#project-at-a-glance) shows the same level and count beside the
project's modules, agents and connectors.

### Summary and filters

Above the items, one line counts what is **loaded**, for example "3 open items loaded · 1 new · 2 seen ·
snoozed items not included · 1 overdue". "Open" means undecided, so items that you have seen or snoozed
are open too.

| Filter | Shows |
|---|---|
| **All open** | Every loaded item |
| **New / unseen** | Loaded items that are not marked as seen or snoozed |
| **Snoozed** | Loaded items that are snoozed |

- Each filter shows how many loaded items it matches. Choosing one sends no request and marks nothing as seen.
- The control plane leaves snoozed items out unless it is asked for them. Until then the **Snoozed** filter says
  "not included", not 0. Choose **Load snoozed items** there, or turn on **Include snoozed items**. An open review
  stays open if its item is still listed unchanged.
- The inbox is read in pages of 50. If not every page is loaded, a notice says so and gives the total that the
  server lists. **More items** loads the next page; the counts and the filter then cover it too.
- If a filter matches nothing, the view says so. **Show all open** goes back to every loaded item.
- An item with an open review, or a decision whose outcome is not known yet, stays listed under every filter.
- Refreshing keeps the filter. Selecting another project goes back to **All open**, without snoozed items and
  for that project only.

### Approve or deny an item

1. Read the item. Text under **Written by an agent or submitter** is a claim, not a verified fact.
2. Choose an action. Only what the control plane allows on that item is offered. To deny, choose
   **Reject**, **Cancel campaign** or **No go**, depending on the item.
3. Check the effect, cost, digest and revision. Add a message; it is required for **Answer** and **Steer**.
4. Turn on **I reviewed the cost, digest and effect shown here.** Steering, and an answer without a
   cost, do not ask for this.
5. Choose **Submit**. **Discard** closes the form and sends nothing.

**Mark as seen** and **Snooze** decide nothing. An approval is not proof that anything ran.

### Change a level

1. Select a project and open **Inbox & involvement**.
2. Under **Level of**, choose **The project**, **One campaign** or **One agent**. For the last two, give
   the campaign ID or agent name. Choose **Show level**.
3. Choose the **New level** and give a **Reason** of at most 500 characters.
4. To raise that setting, turn on **I understand that a higher level lets a signed delegation decide
   without me.** Lowering it needs no confirmation. A scope with nothing set counts as hands-on here.
5. Choose **Set this level**. It applies to the scope and revision on screen.

### When something is refused

Only a person can use this view: the owner, or a person's own session. For an agent's credential it
says so and requests nothing.

| Message | Meaning and next step |
|---|---|
| "This was read too long ago, or the last refresh failed." | Nothing can be changed 5 minutes after it was read. Refresh the inbox, or show the level again. |
| "The inbox was refused, so what was shown is cleared." | The control plane answered 401, 403 or 404, so this identity may no longer see the list. The answer can also come while an item is read again after a decision. Items, counts and open reviews are removed; a decision with an unknown outcome stays. Check the credential, then refresh. After a timeout (408), a server error or a lost connection the items stay. If the list was being read, nothing can be decided until a refresh works. If one item was being read again, only that item stays locked until **Read this item again** works. |
| "Changes are unavailable: …" | The control plane is offline, read-only or not yet checked. Restore the connection first. |
| "This item changed since you read it." (`item_changed`) | Nothing was decided. Review the item again. |
| "This item is already settled." (`item_already_settled`) | Nothing more to do. |
| "This action is not allowed on this item now." (`action_not_allowed`) | Use an action the item offers. |
| "This changed since you read it, or its current state does not allow this." (409) | Refresh and review it again. For a level, someone may have set it in the meantime. |
| "Not permitted. …" (403) | The credential is not the owner's, the record's own approval rules refuse it, or a restored control plane is on hold. |
| "Outcome unknown: …" | The answer was lost. The client reads the record again by itself; if that fails, read it again before you repeat anything. |

On mobile, the root owner credential cannot lock, approve or reject an experiment version or a research
module, or approve or reject a Trading data proposal, because those commands do not accept
[the mobile label](mobile-app.md#security-model). Decide them on desktop or Remote Web, or connect the
phone with the owner's own person session.

In every client, a **Go** given with the root owner credential is recorded, but by default it does not
unlock a later campaign that needs a person's go. Give it from a person's session.

## Read and set a level

The clients do this [in their own view](#in-the-desktop-web-and-mobile-clients). This is the command
line and the API.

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
