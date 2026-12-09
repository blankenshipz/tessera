# ADR 0272: An owner-signed launch plan on the delegation path

## Status

Accepted; built and tested, not deployed. No schema change (still schema 96) and no migration:
the plan lives in the delegation's existing immutable `terms_json`, the limit in the existing
`campaign_steering` row. It narrows [ADR 0122](0122-owner-signed-approval-delegations.md) and
uses the steering limit of [ADR 0061](0061-campaign-pause-concurrency-stage-cancel.md) /
[ADR 0254](0254-configurable-route-limits.md). The number was reserved through the shared
number log, so it does not collide with sibling branches. No
money, custody, guardian-termination, lease-fence, sealed-scorer or self-approval rule changes.

## Context

A launch script held the root owner credential and used it both to submit and to approve paid
work an agent had built. The credential counts as a person, so the self-approval rule (a
delegated approval never comes from the submitter, `self_approval.py`) never applied, and the
delegation's ceiling and count never moved because these were not delegated approvals at all.
The platform already has the sanctioned path (an agent submits with its own credential; a
different credential enrolled with `campaign:decide_delegated` approves under an owner-signed
delegation), but its rule is only ceiling, per-run cap and providers: any spec under the cap
passes. Starting a campaign at a low concurrency limit also needed pause, limit, resume after
approval, with a window in which the runner could reserve stages at the default width.

## Decision

1. **Plan terms on the delegation, not standing approvals.** ADR 0042 standing approvals do
   bind one exact digest, but they are started by the scheduler or a predecessor's success,
   as the human creator (the creator is the submitter), with no submit-then-approve step, no
   MCP tool and one digest per record. They cannot express "an agent submits item X, a
   different identity approves it, never the submitter". The delegation path already has the
   self-approval rule, the server-side ceiling and count, receipts and escalations, so the plan
   is added there as optional terms and nothing in ADR 0042 changes.

2. **Terms** (`delegation_terms.LaunchPlan`, optional `launch_plan` on `DelegationTerms`):
   `items` (1 to 32, unique) of `{spec_digest, max_launches (1 to 100),
   starting_max_concurrent_stages (1 to 64, optional)}` and a plan-wide
   `starting_max_concurrent_stages` (1 to 64, default 1). Signed by a person like every term,
   immutable, part of the terms digest. Absent, it is left out of the canonical form, so every
   existing delegation keeps its digest and its behaviour.

3. **Rule** (`delegation_rules._launch_plan_reasons`, evaluated under the write lock with
   every other check). With a plan, a delegated approval is refused unless the campaign's
   spec digest is listed (`launch_plan_digest_not_listed`) and fewer than `max_launches`
   campaigns with that digest were already approved under this delegation
   (`launch_plan_count_reached`). The count includes cancelled campaigns, so cancel and
   resubmit never launches a digest more often than signed. The plan only narrows: the
   ceiling, per-run cap, providers, `max_approvals`, review rule, program and not-before
   checks all still apply. A refusal is an ordinary `DelegationRefused`: nothing is written,
   it is recorded once as an `escalated` decision with a `campaign.delegation_escalated` event,
   and the owner sees it in `GET /projects/{id}/delegation-escalations`.

   "Submissions per digest" in the request is counted as **approvals** under the delegation:
   a submission nobody approved spends nothing and holds no authority, so counting it would
   only let an unapproved submit use up the owner's signed count.

4. **Starting limit in the approval's own transaction** (`campaign_steering.
   apply_starting_limit`, called from `delegated_approve`). The same transaction that writes
   the approval and makes the campaign `running` writes the `campaign_steering` limit and a
   `campaign.concurrency_limited` event at the approval's revision. The runner reserves only
   from a running campaign under its own write lock, so it can never see the campaign running
   without the limit. The value is `min(plan value, binding layer, any existing limit)`: it
   only narrows and never goes above the ADR 0254 ceiling (the requested and applied values
   are on the event and in the response). It is recorded with `actor_kind: human` and
   `set_under: launch_plan`, because the owner signed it: an agent may lower it and is refused
   `agent_cap_concurrency` if it tries to raise it; a person may raise it as before. This
   retires the pause, limit, resume step for planned launches.

5. **Self-approval unchanged.** The existing check runs first, before any write: a non-person
   approver that is the submitting principal, or of the submitting run tree, is refused
   `self_approval` (or `self_approval_undeterminable`). As before, that refusal is a tool
   refusal and is not written as a delegated decision; the plan's count is not consumed.

6. **Client command** `tessera campaign launch` (`delegated_launch.py`): `--submit-header`
   and `--approve-header` name two private header files. Both are checked with the control
   plane first (`agent_credential_guard.check_agent_credential`: `GET /me`, or the enrolled
   agent's status read); a root owner credential, a person's session or any human-role
   credential exits 78 with `owner_credential_refused` and nothing is sent. Identical tokens
   exit 78 with `submitter_and_approver_same_credential`. It sends no automation or delegation
   label (owner labels; a non-owner sending one is refused). It submits, then asks for the
   delegated approval with the returned revision and digest; one idempotency key (printed when
   generated) makes a retry replay both steps. Control decides; the command decides nothing.

7. **Visibility.** The owner's delegation read adds `usage.launch_plan`: per listed digest,
   `launched` and `max_launches`. An agent's read still withholds usage (audit O-05). The
   creation event gains `launch_plan_items` (a count) when a plan is present. The MCP tool
   `tessera_delegated_approve_campaign` keeps its arguments; its description names the plan.

## Consequences

- An agent session can launch a pre-approved item without the owner credential, the
  delegation's usage moves, and a submitter can never approve its own launch.
- The owner must know each exact digest when signing. A spec that control expands differently
  (defaults, registered profiles) has the digest control reports at submit; sign that one (for
  example from `POST /projects/{id}/campaign-specs/validate`, which applies the same
  expansion and defaults as submit and returns `spec_digest`).
- Not done here: removing the owner credential from agent hosts, enrolling the two agent
  credentials, and order conditions between items (the review's design 1 mentions them; each
  item is independent here). Nothing is deployed.

## Tests

`tests/test_delegated_launch_plan.py` (terms, every refusal recorded as an escalation, over-count
including after cancel, self-approval, ceiling and count consumed, limit in the same
transaction and at the binding layer, the real runner never running more stages than the
limit from its first pass, an agent cannot raise the signed limit) and
`tests/test_campaign_launch_cli.py` (owner and person credentials refused before any write,
same credential refused, a planned launch approved end to end and replayed, an unplanned
digest refused and escalated).
