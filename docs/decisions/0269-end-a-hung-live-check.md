# ADR 0269: Recording the end of a hung live check

## Status

Accepted. No schema change (still schema 96) and no migration. Adds one gated, audited
operation for an owner, and for an agent on its own campaign (same server gate). It builds on
[ADR 0281](0281-agents-operate-their-own-campaigns.md). 0267 belongs to another branch;
this number may need renumbering when that branch lands. No guardian termination proof, lease
fence, money or custody invariant changes.

## Context

When the route's own stop fences an attempt's lease (ADR 0075, ADR 0257) but the live check
keeps polling, the stop tail waits for control's stop confirmation up to the route window
(7200 s). The attempt stays `running`, and it blocks every new hold in its campaign until about
2 hours after launch, and longer in some states. There was no sanctioned action for this.

## Decision

1. **Gate** (`agent_campaign_ops.hang_gate`, server side, fail closed, from control's own rows,
   never host facts). All must hold, or the call refuses with a stable code and writes nothing:
   - the stage's latest attempt is the named attempt, `running`, not settled, Salad phase
     `route_started` or `executing`, with no live receipt (`hang_not_running`);
   - no route-lost resolution is already in flight (`hang_action_in_flight`);
   - the grant is fenced: `cancel_requested` with an epoch past every lease (`hang_not_fenced`;
     unreadable fence state is `hang_fence_unknown`);
   - the first lease issue time is readable (`hang_timestamp_unknown`);
   - now >= first lease issue time + 7200 s (predicted clear) + 1800 s (`hang_too_early`).
   No extra safety condition was added, so the action stays reachable in the hang it is for
   (fenced lease, live check still alive). An external-scoped credential needs
   `campaign:cancel`, as for the other steering commands. For an agent, the ADR 0281 checks
   come first: own campaign (`not_own_campaign`, or "not found" through the own-campaign read), plain-words
   reason (`agent_ops_reason`) and rate (`agent_ops_rate`).
2. **Effect.** `POST /campaigns/{id}/stages/{stage}/end-hung-live-check` (access table:
   propose; store `end_hung_live_check`) writes one event,
   `campaign.hung_live_check_end_requested` (attempt id, stage, attempt, reason, role,
   predicted clear, allowed-from), and bumps the campaign revision. Nothing else. On its next
   pass the campaign runner (`SaladStageDriver._await_outcome`, and `_unwind_claimed` for a
   cancelling campaign) sees the event and takes the existing silent-executor exit early: the
   fenced attempt becomes `unknown`. Its hold stays held and the campaign keeps its slot. This
   holds for running, steering-paused, stopping and cancel-requested campaigns; blocked and
   delegation-lapsed campaigns do not reach that code, so the event is not acted on there.
3. **What it does not do.** It does not confirm a stop (`stop_confirmed` and
   `provider_stop_confirmed` are never set), does not settle or free money, does not kill or
   signal any process, and does not by itself free the campaign or let a new hold be taken.
4. **What frees the campaign.** After the attempt is `unknown`, once the executor records a
   confirmed exit for it (an exit observation with termination confirmed, through
   `report_execution_observation`), a person runs the ordinary reconcile
   (`POST /execution-grants/{grant}/reconcile`; there is no CLI command for it). That settles
   the hold and stops the campaign with `stage_failed:<stage>:observed_unknown`. Before the
   executor's exit is recorded, the reconcile refuses ("requires confirmed termination").
   `observed_unknown` is not retried, so no new attempt is reserved; a new hold needs a new
   decision by a person. The retryable reconcile (`reconcile_retryable`) still needs a
   recorded guardian final and is untouched. The route's answer, on the first call and on a
   repeat, carries `next_step` saying this in plain words.
5. **Idempotent.** The idempotency key replays the same answer; a second request for the same
   attempt answers `already_requested` and writes no second event.
6. **Audit and surfaces.** The event is the control-side record. An agent's call (allowed or
   refused) is also recorded by the host as action `end_hung` and appears in "Actions I took"
   and `tessera agent log`. Owner CLI: `tessera campaign end-hung-live-check --campaign-id ID
   --stage-key KEY --attempt N --reason TEXT --idempotency-key KEY`. Agent tool:
   `tessera_end_hung_live_check` (loop-callable, in the chem-researcher allowlist). The
   watchdog only recommends this action (ADR 0281); it never calls it.

## Why no invariant changes

The action adds only a record and makes the runner take an exit that already existed (the
silent-executor `unknown`), a little earlier. Money stays held until the existing reconcile
settles it, and that reconcile still needs confirmed termination. Guardian proofs and stop
flags are never written. The fenced grant already refuses the child's writes. No direct
database edit and no process control from outside.

## Consequences and limits

- NOT verified: whether the executor can still record its exit observation after the route's
  stop has bumped the lease epoch. In the test fixture the observation is accepted at the
  lease's current epoch. If the fence refuses that write in a real hang, the settle path above
  is blocked, and only ADR 0216-style evidence or the route-window expiry paths remain.
- A refused owner call rolls back and leaves only the HTTP answer.
- The action does not end the hang by itself and does not free the slot; it moves the attempt
  to `unknown` so the ordinary path can settle it once the executor confirms the exit.

## Follow-ups

See ADR 0281's list, in particular: (c) auto-executing the watchdog's recommendation (a
decision for Zach); (e) verify or enable the executor's exit report after a fence; (f) refused
owner calls leave no record; (g) the owner digest is still built from host records, not server
facts.

## Tests

`tests/test_end_hung_live_check.py` (gate boundaries at, just under and just over the allowed
time through the route; one event and no attempt change; `already_requested`; key replay;
refusals with no event; another agent's campaign; a person through the same gate; the reason
code; `next_step`) and `tests/test_end_hung_live_check_runner.py` (the real runner and Salad
driver: `unknown` after the event for running, paused, stopping and cancel-requested campaigns,
hold unchanged; the ordinary reconcile refuses until the executor's confirmed exit, then settles
and the campaign fails with no attempt 2). `tests/test_attempt_facts.py` covers the gate's
boundaries.
