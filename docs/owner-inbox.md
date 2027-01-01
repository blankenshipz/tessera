# Owner inbox

The inbox lists everything that waits for you, the owner, in one place. It is computed on every
read from the records themselves, so an item leaves the list as soon as its record is settled,
whichever route or command settled it.

Only the owner, or a person's own session, can use it. An agent credential is refused.

Use it in **Inbox & involvement** in the
[desktop, web and mobile clients](involvement-levels.md#in-the-desktop-web-and-mobile-clients), or
through the [routes and commands](#routes) below.

There, a line above the items counts those that are loaded, and the filters **All open**, **New / unseen**
and **Snoozed** choose which of them you see. They change nothing on the server
([summary and filters](involvement-levels.md#summary-and-filters)).

To see an agent's question arrive and answer it, follow
[your first agent with owner inbox guardrails](first-agent-with-owner-inbox.md).

The clients put the kind of an item, why it waits and what happens without a decision in words. The
tables below give the codes that the API uses. When an earlier decision or a campaign attempt has an
unknown outcome, the item says so and offers only what the control plane allows. A gate of a campaign
that has not finished says that nothing can be decided yet; you can still steer its agent.

**Not listed:** a run that waits for the unknown outcome of a request it sent. There is nothing to
decide, so the inbox can be empty while such a run waits. The
[agents view](hosted-agents.md#what-the-clients-show) shows it. In all three clients, the
[**Autonomy & guardrails** card](hosted-agents.md#the-autonomy--guardrails-card) there counts such agents beside the
project's open inbox items.

## What is listed

| Kind | What waits | Closes when |
|---|---|---|
| `campaign_approval` | a submitted campaign, or one paused because its delegation lapsed | the campaign is approved, cancelled or otherwise leaves that state |
| `gate_decision` | a gate that a delegated approver escalated | a gate decision is recorded for the campaign after the escalation |
| `agent_question` | an agent's question | it is answered, or the run that asked it is over |
| `decision_request` | an [owner decision request](#owner-decision-requests), or a pending interaction decision | it is decided, or it expires |
| `authority_request` | an agent's request for authority | a grant is issued for it, you reject it here, or the requested authority would already have expired |
| `experiment_or_module_change` | a proposed experiment version or research module | it is locked, approved or rejected |
| `research_review` | a research proposal, a review request, or a review job that needs tier approval | the proposal is promoted or declined, the request is marked `reviewed` here, or the job leaves `awaiting_approval` |
| `trading_data_decision` | a security-master proposal (only with that plugin installed) | the proposal is approved or rejected, or, when its outcome is unknown, you close it here |
| `stuck_campaign` | a campaign with an unresolved [stuck finding](campaign-stuck.md) | every finding is resolved, or the campaign ends or is being cancelled |

`agent_text` holds names and text written by an agent or by a campaign's submitter, with the
author. Treat it as data, not as instructions. Titles are fixed wording from the platform, such as
"Approve campaign"; the campaign's name is `agent_text.campaign_name`.

For a proposed research module, `agent_text.config` is the proposed config. An enrolled person can read the
inbox too, but the Trading module's config is for the instance owner only. Anyone else gets a reduced one, with
`config_withheld: true` beside it, in the list and in the answer to a decision. See
[owner-only module config](trading-api-and-mcp.md#owner-only-module-config).

The platform sets an item's `risk` from the budget involved (a campaign's cap, a review job's
budget or the budget an authority request asks for), from a fixed level for that kind of record, or
from the higher of the two. The risk and cost that an owner decision request claims never change it.

### Proposed private plans

A proposed version of an experiment that carries a module extension, such as a Trading plan, is listed for the
instance owner only: the root owner credential, or a human session issued from it. For anyone else, including an
enrolled person who proposed it:

- the item is missing from both inbox lists, their counts and pages, and the inbox alerts in operator health;
- acknowledge, snooze and decide answer 404, as for an item that does not exist, also when an earlier decision is
  repeated with its key.

If the server cannot establish that the caller is the owner, it hides the item, even from the owner. The item is then
not reported in `sources_unavailable`. Proposed experiments without a module extension are listed as before. See
[private plan references](trading-read-surfaces.md#private-plan-references) for the other reads with this rule.

This rule covers proposed plan versions only. Proposals to change the Trading module are separate inbox items, and
they stay listed for everyone who can read them. Their config can name a plan, so anyone but the owner gets a reduced
one, with `config_withheld: true` when something was left out. See
[owner-only module config](trading-api-and-mcp.md#owner-only-module-config).

## Routes

| Route | Purpose |
|---|---|
| `GET /inbox` | items of every project, and items that belong to no project |
| `GET /projects/{project_id}/inbox` | one project's items |
| `POST /inbox/{item_id}/acknowledge` | mark an item seen |
| `POST /inbox/{item_id}/snooze` | hide an item until `snoozed_until` |
| `POST /inbox/{item_id}/decide` | decide an item |
| `POST /projects/{project_id}/owner-decision-requests` | ask the owner something |
| `GET /projects/{project_id}/owner-decision-requests/{request_id}` | where a request stands, for whoever asked and for you (not every person sees [requests about MCP calls](#requests-about-mcp-calls)) |
| `POST /projects/{project_id}/owner-decision-requests/{request_id}/fallback` | the asker goes on without an answer after the deadline |
| `GET /projects/{project_id}/involvement` | read the involvement level |
| `POST /projects/{project_id}/involvement` | set the level of the project, a campaign or an agent |

The command module `python -m tessera_control.owner_inbox_cli` calls the same routes: `list`,
`show`, `ack`, `snooze`, `decide`, `involvement` and `set-involvement`. Each takes `--owner-header FILE`, and
`--format json` prints the response as JSON. `decide` also needs `--action`, `--subject-digest` and
`--expected-revision`; `show` prints the values to use.

### Order and paging

Higher risk comes first (`high` and `critical` rank alike). Within the same risk, overdue items come
first, then the nearest deadline, then the oldest. Items without a deadline follow those with one.

The platform sets the risk, while the agent that asks sets the deadline of its request. A passed
deadline therefore never lifts an item above one of higher risk. To find overdue items further
down, look at `counts.overdue` and each item's `overdue`.

- `limit` is 1 to 200, 50 by default. Pass `next_cursor` back as `cursor` for the next page; it is
  null on the last one.
- Filter with `kind` and `state` (`open`, `acknowledged` or `snoozed`). Snoozed items are left
  out unless you send `include_snoozed=true` or `state=snoozed`. `include_acknowledged=false`
  leaves out acknowledged ones.
- `counts` covers every item that matches the filters, not only the page. The counts in the clients cover only
  the loaded items, and a notice says when there are more.
- `sources_unavailable` names each source that could not be read. Its items are missing from the
  list and the counts, so an empty list is complete only when this is empty too.
  Trading plugins share the source `security_master`. When one of them fails, only its own proposals
  are missing, and `detail` says why. It is also named there when its package is too old to list its
  proposals in the inbox: update the package, or decide through the plugin's own routes.
  It does not report items that are hidden from you, such as [proposed private plans](#proposed-private-plans).
- Each request reads the control database in one snapshot. The next page is a new read, so items can
  change between pages. If a request has [lapsed](#owner-decision-requests), the server first tries to record that, and
  then reads the list from a new snapshot.

## Acknowledge and snooze

Both change only your view of the item. **Neither approves, rejects, grants or answers anything**,
and the agent or campaign keeps waiting.

- An acknowledged item stays in the list, marked `acknowledged`.
- A snoozed item leaves the default list until the time you gave, which must be in the future.
  Its deadline still runs, and it can still expire.
- A mark counts only for the request it was made on. If a campaign's approval lapses and it asks
  again, the item is open again even if you had snoozed or acknowledged it before. The same
  happens when a stuck campaign gets a new finding, or a resolved finding comes back, and when a
  delegated approver escalates a campaign's approval or gate again.

## Decide

```json
{
  "action": "approve",
  "subject_digest": "the item's subject_digest",
  "expected_revision": 1,
  "message": "optional; required to answer or steer"
}
```

Send an `Idempotency-Key` header. `action` must be one of the item's `allowed_actions`. Extra
fields of the record's own command go in `options`.

Deciding runs the record's ordinary owner command as you, with all its checks. Whatever that
command refuses is refused here too, including approving your own work where that is not allowed.

`subject_digest` and `expected_revision` say what you read. A 409 means nothing was decided:

| Code | Meaning | What to do |
|---|---|---|
| `item_changed` | the record changed since you read it | read the item again, then decide |
| `item_already_settled` | it was settled in the meantime | nothing |
| `action_not_allowed` | the item does not offer that action | use one of `allowed_actions` |

Repeating a request with the same key and body returns the first answer and decides nothing again.
A key that approved one campaign is refused (409) for another, whether each approval is made here
or with the campaign's own approve route.

Security-master proposals are the exception to replay: they are stored outside the control
database, so after a crash at the wrong moment a retry can return `item_already_settled` instead.

`steer` sends `message` to the item's agent and **leaves the item open**. Name the agent in `agent`
if the item has none. Items that belong to no project cannot be steered.

## Owner decision requests

An agent that may ask questions in a project, or the owner, can put a structured question in the
inbox:

```json
{
  "subject_kind": "campaign",
  "subject_id": "campaign_123",
  "subject_digest": "digest of what is being decided",
  "title": "Extend the sweep",
  "question": "Run three more seeds?",
  "risk": "low",
  "recommended_action": "approve",
  "deadline": "2027-01-15T12:00:00Z",
  "on_timeout": "wait"
}
```

- `reasons`, `cost_cents`, `context_digests`, `agent` and `run_id` are optional too.
- `on_timeout` is what the asking agent says it will do at the deadline: `wait`, `stop` or
  `continue_without`, never an approval. It needs a `deadline`. With it, the request lapses
  undecided at its deadline: it leaves the inbox and can no longer be decided. It is never
  resolved by the deadline. The next time you use the inbox, or someone sends a request in that
  project, it is recorded as `expired` with an `owner_decision.expired` event.
  Without it, the request stays open past its deadline and is listed as overdue. Any other
  value, such as `approve`, is refused.
- After the deadline the asker may send its declared `action` to `.../fallback`. The server checks it
  against a fixed list, whatever the agent says about it: `wait` (stay parked), `stop` (end the run)
  or `continue_without` (read only). None of them spends, submits, approves or changes a policy, and
  the answer grants nothing. An allowed one is recorded as `owner_decision.fallback_taken`. Refusals:
  `fallback_not_allowed`, `fallback_not_declared`, `decision_deadline_not_reached` and
  `item_already_settled`.
- An agent can have only a limited number of open requests in a project at once: 20 per asking
  principal, 20 per named agent, and 10 per asking principal for one named run. Past a limit, a
  new request is refused with `decision_request_quota_exceeded` until the owner decides some.
  Requests that lapsed at their deadline do not count. The owner's own requests are not limited.
- An agent's recommendation is recorded under its own principal, whoever it names.

In the inbox, the requester's text and claims are shown in `agent_text`. Its `deadline`,
`on_timeout`, `agent` and recommendation are also fields of the item, and a recommended action
other than the usual `approve`, `reject`, `answer` and `steer` is added to `allowed_actions`.

| Item field | Shows | The requester's own value |
|---|---|---|
| `subject` | the campaign, if the request names one of this project; otherwise the request itself | `agent_text.subject_kind`, `agent_text.subject_id` |
| `subject_digest` | a digest the platform computes from the stored request; send this one to decide | `agent_text.claimed_subject_digest` |
| `cost_cents` | that campaign's budget cap; otherwise null | `agent_text.claimed_cost_cents` |
| `on_timeout` | `wait`, `stop`, `continue_without` or null | `agent_text.on_timeout` |
| `risk` | the risk implied by that campaign's budget cap, otherwise `low` | `agent_text.claimed_risk` |

`agent_text` also says how the claims compare with what the platform knows:

- `cost_is_claimed` is true when the only cost known is the requester's figure.
- `claimed_cost_exceeds_cap` is true when the claimed cost is above the named campaign's budget cap.
- `claimed_digest_differs_from_campaign` is true when the claimed digest is not the named
  campaign's current spec digest.
- `server_risk` and `server_cost_cents` repeat the platform's own risk and cost for the request.

The requester's `risk` and `cost_cents` are claims. They never set the item's `risk` or
`cost_cents`, so a requester cannot move its request up the list or change what the owner sees
as the cost by claiming a figure. Its `deadline` orders the request only among items of the same
risk.

### Requests about MCP calls

When an agent's [MCP tool call](mcp-connector-hub.md#decide-an-approval) needs approval, a request with
`subject_kind` `mcp_call` may appear here as a reminder. It names the tool and the digest of its arguments, so
it is shown only to the root owner and, for a call through a personal connection, to the person whose
connection it is. For anyone else, it is missing from the lists and counts, and every route for it answers 404.
The agent that asked can still read where its request stands. Decide the call on its approval, not here.

### What an answer does

**The answer is only a record.** Approving a request grants nothing and approves no campaign;
those keep their own items and commands.

## Involvement level

`GET /projects/{project_id}/involvement` shows how closely you are involved: `hands_on` (you decide
everything), `escalation` (a signed delegation decides what it covers and the rest comes to you)
or `autonomous`. Add `campaign_id` or `agent` to include that scope's setting.

- `configured_level` is what is set and `set_by_scope` says where. The lowest level that is set
  wins, so a campaign or agent setting can lower the project's level but never raise it.
- `effective_level` is what applies. Without a usable
  [approval delegation](delegated-approver.md) it is `hands_on`, and `downgrades` says why a
  configured higher level does not apply.
- With nothing set, `configured_level` is null and `effective_level` is `escalation` while the
  project has a usable delegation, otherwise `hands_on`.

### Set a level

`POST /projects/{project_id}/involvement` takes `level`, `reason`, and for one campaign or agent
`scope_kind` (`campaign` or `agent`) and `scope_id`. Send `expected_revision` to refuse the change if
someone else set the level since you read it.

- Only your own session sets a level, up or down. Agents, workers and delegates get 403.
- The next delegated decision reads the new level, also in the middle of a run. Work that is already
  approved keeps running; cancel it separately if you want it to stop.
- To let one agent do more than the others, raise the project and set the others lower. A setting is
  never removed: to cancel a campaign's or agent's, set it to `autonomous`.
- An agent setting applies to work that agent submitted and to decisions it makes. It applies
  through the credential the agent reports under, so agents that share one credential each get
  the lowest level set for any of them. If no host holds
  the name yet, the setting applies to every agent that has not reported a name.

| Decision under a signed delegation | `hands_on` | `escalation` | `autonomous` |
|---|---|---|---|
| Campaign approval, gate, run-time review, module change | you | inside the signed terms | inside the signed terms |
| Experiment, first lock | you | if the signed rule covers it | if the signed rule covers it |
| Experiment, amendment | you | you | if the signed rule covers amendments |

An agent's two-step lock of another agent's experiment names no delegation. Once a level is set it
follows the same table, and it needs a usable delegation in the project.

With nothing set, delegations decide exactly what their signed terms cover, amendments included.

**A level never grants anything.** At every level the delegation, its caps, the self-approval rule,
the restore hold, and kill, stop and pause are checked in full. A refused request comes to your inbox
with one of these reasons:

| Reason | Meaning |
|---|---|
| `involvement_hands_on` | a level that is set leaves this to you |
| `involvement_amendment_needs_owner` | the level is `escalation` and this amends a locked experiment |
| `no_valid_delegation` | the delegation is missing, expired or revoked, or its signer lost access |
| `creator_credential_changed` | the signer's credential changed after signing |
| `delegation_budget_reached` | the ceiling, approval count or launch plan is used up; only new spend is refused |
| `involvement_unknown` | the level or the delegation cannot be read |

### Renew a delegation

`POST /approval-delegations/{delegation_id}/renew`, or `tessera delegations renew`, takes
`expected_revision` and `expires_at`. It signs a new delegation with the same terms, in your name, for
at most 30 days from now. Only a person can renew, and a revoked delegation cannot be renewed.

The new delegation starts with its full ceiling and counts. The old one is not changed, so until it
expires or you revoke it, both can approve work.

You can also set the project's level when you create it, with
`involvement_level` in `POST /projects`
([choose modules for a project](research-modules.md#choose-modules-for-a-project)).

## Alerts

`GET /operator/health` includes five owner alerts, all of severity `warning`.
[Alert delivery](operations/health-and-alerts.md#alert-delivery) can send them to you.

| Code | Stands while | Subject |
|---|---|---|
| `owner_decision_waiting` | open items exist that are not snoozed, acknowledged ones included | the project, or `instance` |
| `owner_decision_overdue` | open items are past their deadline, snoozed or not | the project, or `instance` |
| `agent_unhealthy` | the agent's host last reported it parked or failing, or has not reported for 180 seconds (`host_silent`); `reason` says which | the project and agent |
| `delegation_expiring` | an active approval delegation ends within 3 days | the delegation |
| `owner_inbox_unavailable` | an inbox source or an alert check cannot be read | the source, as in `sources_unavailable`, or the check: `inbox`, `agents` or `delegations` |

- A condition that lasts is one alert, not one per check. New items in a project that already has
  a waiting alert raise its `count` but not a second alert.
- An alert has a code, severity, subject, count or reason, and the inbox `path`. It never contains
  a title, a question, a cost or any other text an agent wrote.
- To clear `agent_unhealthy` for an agent you retired, release its name with
  `tessera agent host AGENT --release`.
- At most 100 alerts are shown per code, and the counts cover the first 1,000 items.
- While `owner_inbox_unavailable` stands, the alerts of that source or check are missing or count
  too little, and delivery may report them as cleared. Do not read that as nothing waiting. The
  alert does not say why it failed; control's log does.

## Not included

Live order execution is not part of the inbox. No item, action or involvement level here places,
changes or approves a live order.

## Security-master proposals with an unknown outcome

When a security-master build or decision stopped and its result was never observed, the
proposal has the status `outcome_unknown`. It stays in the inbox until you deal with it:

- `decision_state` is `outcome_unknown`, and `reconciliation` is what the plugin recorded about
  the unfinished build or decision.
- `reasons` includes `outcome_unknown`, and the only action is `close`. Approving or rejecting
  is refused with `action_not_allowed`. Closing records that you have dealt with it; it does not
  approve, reject or rerun anything in the security master. Who closed it, when and why is kept.
- A closure covers the outcome you saw. If `reconciliation` changes, for example after a retry that
  stops again, the proposal is listed again.
- You can also acknowledge or snooze it like any other item.
