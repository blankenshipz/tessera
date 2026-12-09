# ADR 0281: Agents operate their own campaigns

## Status

Accepted. No schema change (still schema 96) and no migration. Narrows ADR 0254 and ADR 0256:
an agent may now only lower a campaign's concurrency limit; a person raises it. Builds on ADR
0201 (tool registry), ADR 0203 (agent loop) and ADR 0256 (live agents supervisor). No money,
custody, guardian-termination, lease-fence, sealed-scorer or self-approval invariant is
weakened. The ending of a hung live check (work package C of the same lane) is recorded
separately in [ADR 0269](0269-end-a-hung-live-check.md).

Numbering: written as ADR 0268; renumbered to 0281 at integration because ADR 0268 is the
offline WAL switch, which landed first.

## Context

Zach wants routine operational decisions delegated to the on-platform agents. Before this
change an agent loop could read, propose and submit a campaign, lower or raise an agent-set
concurrency limit, keep notes and ask the owner. Pause, resume, cancel, cancel-stage and the
stage retry existed on the platform but were not callable from the agent loop. Overnight
monitoring was done by hand-written per-queue monitors, which flapped: one heartbeat give-up
was counted several times, and a burst of HTTP 503 answers with no lost lease paused a campaign.

## Decision

1. **Five operations, own campaigns only.** `tessera_pause_campaign`,
   `tessera_resume_campaign`, `tessera_cancel_campaign`, `tessera_cancel_campaign_stage` and
   `tessera_rerun_campaign` (the route that actually performs a retry, in `failed_stages`
   mode) are loop-callable, next to `tessera_limit_campaign_concurrency`. The checks run at two
   layers: the agent host (`tessera_agent.agent_ops`, `PolicyToolExecutor.operate`) and the
   control server (`tessera_control.agent_campaign_ops`, called inside the existing steering,
   cancel and rerun commands). The server does not trust the host. No new route was added for
   these five.
2. **Guardrails and refusal codes.**
   - Own campaign only: the campaign's submitting principal must be the calling agent
     (`not_own_campaign`, 403). The existing read filter already hides another agent's or a
     person's campaign from an agent, so the route usually answers "not found", the same as a
     missing id.
   - Concurrency lower-only: through the agent loop the limit may only go down or stay the
     same. Any raise is refused at host and server (`agent_cap_concurrency`, "a person raises
     limits"). No agent call touches the project, operator or route layers.
   - No money changes: no agent tool changes a cap, budget, delegation, price or project
     budget. `tessera_reduce_campaign_budget`, approval and budget tools stay out of the loop
     set and the chem-researcher allowlist. A retry needs an explicit cap and passes the
     submit caps.
   - Sealed data: every operation goes through `sealed_refusal` (`sealed_partition`) like any
     other call. None returns sealed data.
   - Retry only infrastructure failures: an infrastructure failure class is retried; a
     scientific or verdict failure never is (`agent_retry_not_infra`). The retry must use
     `failed_stages` mode (`agent_retry_mode`) and stay inside the spec's own infrastructure
     retry budget (`agent_retry_budget`). A container that exited non-zero is no longer
     infrastructure by itself: it is retried only under the exit-1 rule below.
   - Reason required: 1 to 300 plain-words characters, stored, never executed
     (`agent_ops_reason`). An idempotency key is required as for every write.
   - No flapping: at most 6 agent operations per campaign per rolling hour (`agent_ops_rate`);
     no resume within 5 minutes of the same agent's pause (`agent_ops_too_soon`). A second
     cancel of the same campaign or stage is a no-op answer, not an error.
   - Cancel safety: cancel goes only through the existing cancel routes and all their checks
     (held exposure, guardian termination). An agent cancel never forces a settle.
3. **Exit-1 rerun rule** (`retry_exit1_identical`). A stage whose container exited with code
   1 (`salad_container_exited_nonzero`) may be rerun by an agent only when the server's own
   recorded facts show: exit code 1, the guardian's stop confirmed, the money exposure closed
   (the attempt settled), and the container-log digest either empty or identical to an earlier
   exit-1 crash's digest in the same organisation; and at most 2 such reruns per campaign
   (counted from `campaign.rerun_submitted` events with `agent_rule=exit1_identical`). Any
   missing or unreadable fact refuses with `retry_exit1_identical`. Only the digest is read,
   never the log text. Exit code 2 and other codes are reported, not rerun. The exit-1 count,
   the tree's agent retry budget and the rate guard are counted again inside the new
   submission's write transaction, so two concurrent reruns cannot both pass them.
4. **One facts read.** `tessera_campaign_watch_facts` (`GET /campaigns/{id}/watch-facts`,
   declared read, scope `campaign:logs`) returns, per stage's latest attempt: state, failure
   class, exit code, whether an outcome is recorded, whether the live check is running,
   whether the lease is fenced, the first lease issue time, the predicted clear time, hung,
   stop confirmed, exposure open and the output digest; plus the distinct
   `campaign.salad_route_lost_no_receipt` events (ids and times). An agent reads only its own
   campaign. The server's retry check uses the same function.
5. **One watchdog policy.** `tessera_agent.watchdog_policy.decide(Snapshot, WatchdogConfig)` is
   deterministic and side-effect-free. It returns PAUSE, RESUME, REPORT_HANG,
   RECOMMEND_END_HUNG, RERUN, REPORT or NOOP. Defaults (`WatchdogConfig`, Fable's rules):
   - Pause only for: a lost lease on an otherwise healthy stage; 3 or more distinct give-up
     events in 10 minutes; swap used of 10 GB or more; available RAM below 0.5 GB.
   - Database busy, HTTP 503 and OperationalError never pause; they are only counted and
     reported. A lone hung or lease-less attempt never pauses its campaign.
   - Events are counted by distinct id; the same events never cause a second pause.
   - Resume after 5 calm minutes with available RAM of at least 1 GB, and only a pause the
     watchdog itself made (a pause by the model loop is left for the loop or a person). Events
     count as known (an empty list) when the watch-facts read answered with its lost-lease list;
     if that read fails, events are unknown and nothing is resumed. There is no "30 minutes
     after a crash" rule.
   - A hang blocks only its own campaign. Predicted clear = first lease issue time + 7200 s.
     The prediction is reported once. Ending it is recommended only when now is at least 30
     minutes past the prediction and the lease is fenced. The recommendation is not acted on
     automatically.
   - Unknown or unreadable inputs never cause a pause, except host RAM and swap read locally.
     Failing closed means taking no destructive action.
6. **Watchdog runner.** `tessera_agent.watchdog_runner`, built by
   `agent_supervisor.build_watchdog`, runs inside `tessera-agents.service` at most every 5
   minutes, and only while the agent has live campaigns (its own proposals in a live state with
   a campaign id). It never calls the model. It reads watch facts, stage status and the
   campaign revision with the agent's run credential through the same gate the loop uses, and
   host RAM/swap from `/proc/meminfo`. It acts through `PolicyToolExecutor.operate` with
   `by="watchdog"`, so every pause or resume is own-campaign-only, rate-guarded and audited. A
   paused or killed agent's watchdog does nothing, and status says so. Each read's duration is
   recorded in the watchdog's result.
   In practice the watchdog does not rerun exit-1 crashes: it looks only at live campaigns, and
   a campaign whose stage failed has left the live set (the supervisor follows campaigns before
   it watches) by the time the rerun route would accept it. Exit-1 reruns come from the model
   loop, which is woken by `campaign_failed` and calls `tessera_rerun_campaign`; the server
   applies the exit-1 rule in section 3 to that call. The policy's RERUN decision stays tested
   but is not reached by the runner today.
7. **Audit and digest.** Every attempted operation (allowed, refused or failed, by the loop or
   the watchdog) is recorded on the agent's proposal log (`op_records`) and is a line in
   `tessera agent log`. Server events carry the reason. `tessera agent status` (owner
   `GET /agents/{agent}`) shows "Actions I took" in plain words, refusals included ("I tried
   to ... and was refused because ..."), and a watchdog line.

## Consequences

- An agent can keep its own campaigns running overnight without a person, but cannot spend
  more, widen a campaign, touch another principal's campaign, or rerun a scientific failure.
- Tests that assumed "an agent may raise an agent-set limit" were changed to the new rule
  (`tests/test_agent_policy.py`, `tests/test_configurable_route_limits.py`).
- Server-side refusals roll back with their transaction. An agent's refusals are recorded by
  the host; a refused call made by a person leaves only the HTTP answer.

Honest gaps in the watchdog's signals:

- Executor heartbeat or renewal give-ups and lease expiries are recorded only in the
  guardian's private records, not on the control side. The watchdog reads them as unknown, so
  the give-up rule never pauses today.
- A lost lease is read from `campaign.salad_route_lost_no_receipt` events, but nothing yet says
  whether the stage was otherwise healthy (`stage_healthy` is unknown), so a lost lease never
  pauses today either.
- So the only pauses the watchdog takes today are for host RAM and swap.
- The owner's digest is built from the host's own action records, not from server facts.

## Follow-ups

a. A control-side record of executor heartbeat/renewal give-ups and lease expiries.
b. A way to judge a "healthy stage" when a lease is lost.
c. Auto-executing the end-hung recommendation from the watchdog (ADR 0269); a decision for Zach.
d. Pause/resume flapping metrics.
e. Verify, or enable, the executor's exit report after the route's stop has fenced the lease
   (ADR 0269).
f. Refused owner calls leave no durable record.
g. The owner's digest is still built from host records, not server facts.

## Tests

`tests/test_agent_campaign_ops.py`, `tests/test_retry_exit1_identical.py`,
`tests/test_attempt_facts.py`, `tests/test_watchdog_policy.py`, `tests/test_watchdog_runner.py`,
`tests/agent_evals/test_agent_supervisor_watchdog.py`, plus the changed lower-only cases in
`tests/test_agent_policy.py` and `tests/test_configurable_route_limits.py`.
