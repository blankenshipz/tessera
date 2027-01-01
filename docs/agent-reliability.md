# Reliability of hosted agent runs

This page explains what a [hosted agent](hosted-agents.md) does when something around it fails: what
it retries, when a run waits, what ends a run, and what happens to your messages. It is for the
people who own a project and those who operate `tessera-agents.service`.

Three rules hold throughout:

- An outage outside the run makes the run wait. It does not end the run at once.
- An action whose result is unknown is never treated as refused, and never sent again as a new action.
- A kill, then a stop, wins over every kind of waiting.

## What is retried automatically

| What failed | What happens |
|---|---|
| A model call: rate limit, overload, server error or no answer | repeated after a delay, see [waiting for the model provider](#waiting-for-the-model-provider) |
| A model call that was lost when the service died | made again; the lost call is charged at its highest possible cost, because it may have been billed |
| Reading the stop, kill and pause signals | read again after 2, 3 and 5 seconds, then the run parks |
| A changing call (for example a submit) without a definite answer | sent again with the same idempotency key, three times in all, then the run parks |
| An answer cut off at the output limit | the model is asked once to continue. A tool call in a cut-off answer is never run |
| A run that failed before it finished with its wake | a new run gets the same wake, see [owner messages and wakes](#owner-messages-and-wakes) |
| Reading the inbox or sending a report | tried again with a growing delay of at most 60 seconds. No new run starts while the inbox is unreadable |

Some model failures are final and are not repeated: refused credentials, an invalid request, a used-up
quota (`model_quota_exhausted`) and a request the host refused to send (`model_egress_refused`).

A failed model call gives its reserved cost back only when it is known to be unbilled. Otherwise the
run is charged the highest possible cost of that call.

## What parks a run

A parked run is not finished. Its log is kept, and the host looks at it again on every pass (about
every 15 seconds) and continues it from the log. It does not repeat tool calls that have a
recorded result.

| State | Why the run waits | It continues when | Limit |
|---|---|---|---|
| `waiting_outcome` | a changing call was sent and its result is unknown | the control plane gives a definite answer | none; a stop or kill ends it |
| `waiting_signals` | the stop, kill and pause signals cannot be read | they can be read again | the run's time limit, then `stopped` with `signals_unavailable`. None while a call it sent has no known result |
| `waiting_provider` | the model provider needs a longer wait | the wait is over | 8 failed calls in a row or 6 hours, then `failed` with `provider_retries_exhausted` |
| `waiting_ledger` | the spend ledger does not answer, so no cost can be reserved | the ledger reserves the same amount | the run's time limit, then `failed` with `spend_ledger_unavailable` |
| `paused` | you paused the agent | you resume it | none |

Time in `waiting_signals` and `waiting_ledger` counts as run time. Time in the other three does not.

A run can also park in `waiting_owner` (a question for you) or `waiting_campaign`; see
[run states](hosted-agents.md#run-states). A run whose subtask is parked waits with it.

While a run is in `waiting_signals`, `waiting_provider`, `waiting_ledger` or `paused`, the agent
starts no other run. New wakes are kept. A run in `waiting_outcome` does not hold up other runs.

### Waiting for the model provider

- If the provider names a wait, the run never asks sooner than that.
- Otherwise the delay starts at about 2 seconds and doubles each time, up to about 15 minutes. It
  varies by up to a quarter either way.
- A delay of up to 20 seconds is waited out inside the run. A longer one parks it.
- The count starts again after a successful call. The 6 hours start at the first failure in the row,
  and the run ends early if the next wait would pass them.

## What ends a run

| State | Code | Meaning |
|---|---|---|
| `completed` | none | the model gave a whole final answer |
| `failed` | `answer_truncated` | the answer was cut off again after the one continuation; the text so far is kept |
| `failed` | `answer_empty` | the final answer had no text |
| `failed` | `answer_refused` | the model refused to answer |
| `failed` | `no_progress` | the same call kept giving the same result, see below |
| `failed` | `stuck` | six steps in a row brought no new output |
| `failed` | `wall_clock` | the run's time limit passed |
| `failed` | `provider_retries_exhausted` | the model provider kept failing |
| `failed` | `spend_ledger_unavailable` | the spend ledger stayed away until the time limit |
| `failed` | `model_spend_unsettled` | the cost of a model call could not be settled |
| `failed` | `run_quarantined` | the host gave up on the run, see [quarantine](#a-run-that-keeps-failing) |
| `failed` | another code | for example a final model error such as `model_call_failed` |
| `step_limit` | `step_limit` | the run used its steps |
| `budget_exhausted` | `budget_exceeded` or the code of a spend cap | the run or a cap has no money left. This is a real refusal, not an outage |
| `stopped` | `run_stopped` | a person stopped it |
| `stopped` | `signals_unavailable` | the signals stayed unreadable until the time limit |
| `killed` | `killed` | the kill switch |

**Repeated calls.** Calls count as repeats only when both the arguments and the result are the same;
a different result starts the count again. After the second unchanged repeat the model is warned.
After the fourth, the run ends with `no_progress`. In a run that may wait for campaigns, status reads
are exempt from this count, but `stuck` still applies. A run started before the upgrade keeps the
older rule and ends with `stuck`.

Reports add a `harness_code` when a guard ended the run:

| `harness_code` | Run codes |
|---|---|
| `harness_stuck` | `stuck`, `no_progress` |
| `harness_budget` | `step_limit`, `wall_clock`, `budget_exceeded` and spend caps |
| `control_unreachable` | `signals_unavailable`, `spend_ledger_unavailable` |
| `provider_unavailable` | `provider_retries_exhausted` |

### The last step is a handoff

A run that has made at least one step keeps its last affordable step for a handoff. It asks for one
when one step is left, when the budget would not cover one more step and the handoff after it, or
when little time is left (5% of the time limit, at most a minute). A run ending with `no_progress` is asked too.

Work comes first. If the first step gave no result, for example because its call was refused, the
second step is not used for a handoff.

The budget rule is the same for every budget. The next step is expected to cost as much as the most
expensive one so far, and at least one cent. For the handoff the run keeps the highest possible cost of
a call, plus what the last step added to it, because the conversation grows. For example, with 26 cents
left, a dearest step of 6 cents and a handoff reserve of 16, the run goes on; with 21 cents left it is
asked for its handoff. A run can still end without one when a step costs much more than every step
before it. `describe_capabilities` shows the reserve as `handoff_reserve_cents`, beside
`budget_cents_left`.

The model is asked to write what it did, what is still open and the next step. No tool call runs in
this step. The text becomes the run's final text, and the run still ends with the state and code of
the limit. A stop, a kill or an unsettled model cost keeps its own code. Runs that end in other ways,
such as `stuck`, have no handoff.

## A submit whose answer was lost

A timeout, a lost connection, a server error or an unreadable answer does not say whether a campaign
was created. The host handles this without creating a second one:

1. Before it sends a submit, the host records it as open, with its idempotency key.
2. Without a definite answer, it sends the same request again with the **same key**. The control
   plane looks up the key first. If the first request created the campaign, it returns that result,
   even if the preview has since expired.
3. After three tries the run parks in `waiting_outcome`. On each later pass it asks again, before it
   takes any other step.
4. A success settles the submit, and so does a refusal that the control plane gives only after it
   looked up the key, such as `preview_expired`. The run then continues. Some refusals of a repeated
   request can come before that lookup. They say nothing about the first request, so the submit stays
   open and keeps its hold: a 401 or 403, `tool_unavailable`, `tool_not_allowed`, `invalid_request`,
   and a 404 or 422 without a code.

If the host itself was down, it settles the open request first when it is back. The run's time, step
and cost limits are applied after that, so a long outage cannot leave a campaign unrecorded. A stop or
a kill still comes first.

The control plane answers 503 with `commit_in_progress` while the first request is still at work.
The host then keeps the same key.

While a submit is open:

- its cost and its campaign count against the agent's caps, as if it had been created;
- a submit of the same specification by the project's agents on this host is refused with
  `submission_outcome_unknown`;
- `read_agent_budget` shows it to the agent under `unresolved_submissions`.

Stage retries are held against the caps in the same way. While the run is open, other changing calls
are also sent again under their own key and can park the run.

**If a run ends with an open request,** for example because you stopped or killed it, the run does not
send it again. Its log lists the request under `unresolved_commits`, and it keeps counting against the
caps because the campaign may exist. The same holds for a [quarantined](#a-run-that-keeps-failing) run,
except that nothing is added to its log. Ending a run never settles its open requests: until one is
settled, the agent's next run cannot submit the same specification either. What happens next depends
on the call:

- **Submits:** the host finds out what happened, then releases the caps or records the campaign. It
  waits 16 minutes, until the preview has expired, and then repeats the request with the same key.
  By then the control plane can only return the first result or refuse, so this never creates a
  campaign for a run that you stopped.
  The host asks at growing intervals of up to a minute until the answer is definite, but not while
  the agent is paused or killed. The service log names each settled submit.
- **Other changing calls, stage retries included:** the host never sends them again. If the first
  request had not arrived, a repeated one would be a new action after the run ended. The control
  plane has no way to look up such a call without sending it, so its outcome stays unknown and it
  stays listed under `unresolved_commits`. The service log names it once each time the service
  starts. Check on the control plane whether it took effect, for example whether the observation or
  the new campaign is there.

An unsettled call that is not a submit affects the caps like this:

| Call | What it holds |
|---|---|
| Stage retry | its cost counts for the UTC day and week in which it was sent. It also keeps one place under `max_live_campaigns`, and the same retry stays refused with `submission_outcome_unknown`. Neither ends by itself, and there is no command to release them. If the agent needs the place, raise `max_live_campaigns` in its policy file. The limit on live campaigns is the lower of that and the project's `max_concurrency`, which a person sets; if the project's is lower, raise it too, or raising the policy alone frees no place |
| Review job | its budget counts against `model_cents_per_day` until the UTC day ends |
| Any other, such as an observation, a pause or a resume | nothing |

## Owner messages and wakes

A wake (your message or answer, campaign news or a scheduled check-in) belongs to the run it started
until that run is done with it.

- **Delivered:** the run completes, or parks on a question for you or on a campaign. If the run fails
  after that, the wake is not tried again.
  A run that ended at its own step, time or cost limit has also delivered its wake if it wrote a
  handoff.
- **Returned:** the run ends any other way. A new run gets the same wake after 30 seconds, then 60
  seconds. Its goal lists what the earlier attempts sent, unknown results and campaigns first, and
  tells it to check before doing any of it again. Results that do not fit are shortened, and
  `read_goal_details` has the full list.
- **Waiting for a daily cap:** the run ended because a daily model spend cap was used up
  (`agent_cap_model_day` or `model_spend_cap_exceeded`). This is not a failed attempt. The wake is
  tried again just after the next UTC day begins. Until then no scheduled check-in starts a run.
  A single model call that no new day would allow is different, and counts as a failed attempt. Its
  highest possible cost is above the agent's whole `model_cents_per_day` (`agent_cap_model_call`), or
  above the control plane's per-call cap or whole daily cap (`model_spend_call_cap_exceeded`). Raise
  that cap or lower the profile's limit per call, then send the message again.
- **Set aside** (`dead_letter`): the third attempt failed, or a run ended at its own limit without a
  handoff twice in a row. The wake is not tried again and the agent is
  reported as `agent_unhealthy`. Fix the cause first. An attempt may have done part of the work, or sent a
  request whose outcome is unknown, so check the log and the campaign list before you ask for it again.

A run that you stopped or killed is not retried; its undelivered wake is set aside at once, without
marking the agent unhealthy. Both kinds count in `undelivered_wakes`.

Messages that arrive while a wake is being retried are kept and delivered separately. Wakes and their
attempts survive a restart of the service. Delivery is **at least once**: a later run can see a
message that an earlier one already acted on.

### Long goals

A run's goal has room for 8,000 characters. If its items do not fit, their texts are shortened evenly
and every item keeps its ID. The run gets the tool `read_goal_details` to read the full texts page by
page. If there are so many items that the IDs alone do not fit, the goal lists as many as it can and
says how many more are only in the details. Nothing is dropped without saying so.

## When one agent fails

Each agent is handled separately, so the others keep running.

### A run that keeps failing

If the host itself fails while working on an agent, for example because a run's log is damaged, the
agent is reported as `tick_failed` and tried again on the next pass. After three failures in a row on
the same run, that run is **quarantined**: it is never continued, and its log is kept as it is. Its
wake goes to a new run on the next pass and counts as one failed attempt. If the wake was already
delivered, the agent gets a check-in instead. A successful pass resets the count, and so does a
failure on another run or outside any run.

A failure outside any run, for example while the host takes in the inbox or prepares a report, never
counts against a run, and `run_id` is then `null`. The agent's runs go on once the cause is gone.

A submit that the quarantined run left open stays open. It still counts against the caps, and the new
run cannot send the same specification again until the host has
[found out what happened](#a-submit-whose-answer-was-lost).

### An agent that is refused

| Code | Meaning |
|---|---|
| `profile_refused` | the agent's profile or policy file is missing, unsafe or invalid, or the agent could not be set up |
| `toolset_refused` | the control plane no longer offers one of its tools as the host expects |

A refused agent is not hosted and is tried again every 60 seconds. The service log names the reason.
If the project cannot be read from the agent's files, the refusal is only in that log.

The service itself refuses to start (exit code 78) when something the agents share is unusable, such
as the credential or the platform manifest, or when no agent is configured (`no_agents_configured`).

### Tool compatibility

When it sets up an agent, the host compares the tools that agent uses with those the control plane
offers. Additions are accepted: new tools, new optional arguments, more answer fields and new refusal
codes. These changes refuse the agents that use the tool:

| Code in the service log | What changed |
|---|---|
| `tool_removed` | the tool is gone |
| `tool_permission_changed` | it needs another permission |
| `tool_route_changed` | its route, method or way of being called changed |
| `tool_input_changed` | an argument was removed or narrowed, or a new one is required |
| `tool_output_changed` | an answer field was removed or changed |

To fix this, regenerate the platform manifest with the installed release, as described in
[hosted agents](hosted-agents.md#files), and restart the service. The manifest is read only at start.

## Pause, stop and kill

| Control | Effect on open runs | Afterwards |
|---|---|---|
| Pause | a working run parks as `paused` before its next model or tool call; a parked run stays parked | `resume` continues the runs and delivers the wakes that were kept |
| Stop | the agent's open runs end as `stopped` with `run_stopped`, parked ones too | the agent stays active, and a new wake starts a new run |
| Kill | every open run ends as `killed`, parked ones too | nothing starts until the kill is cleared; ended runs stay ended |

- A kill wins over a stop, and both win over a pause and every parked state.
- A stop still works while the agent is paused.
- A pause applies to the runs that the host reported for that agent, whatever their IDs look like. A run
  that was never reported is matched by the agent name at the start of its ID.
- A run sees these controls before its next model or tool call. A call that is already under way is not
  interrupted.
- While the signals cannot be read, the run starts no model or tool call.

See [talking to it and stopping it](hosted-agents.md#talking-to-it-and-stopping-it) for the commands.

## What the owner sees

`tessera agent status AGENT` shows the agent's state, including the parked states above,
`tick_failed`, `profile_refused` and `toolset_refused`, and how the last run ended.
`tessera agent log AGENT` shows the reported log.

The details below are in the `status` object of `tessera agent status AGENT --format json`. The text
output does not show them.

| Field of `health` | Meaning |
|---|---|
| `code` | `null` when nothing is wrong; else `agent_unhealthy`, `tick_failed`, `profile_refused`, `toolset_refused` or one of the four `waiting_*` states in the [parking table](#what-parks-a-run) |
| `state`, `run_id` | the agent's state and the run it concerns |
| `parked_since` | since when that run has been parked, in Unix seconds |
| `consecutive_failures`, `last_failure_at` | failures in a row (for `tick_failed`: on the same run, or outside any run), and when a run last failed with its wake |
| `undelivered_wakes` | wakes that were set aside. This count does not go down when the agent recovers |

`agent_unhealthy` clears when a later wake is delivered.

`code`, `run_id` and `parked_since` name one run at most, and a failure code hides that a run is parked.
`parked_runs`, beside `health`, lists every parked run with its `run_id`, `state` and `parked_since`, those
in `waiting_outcome` first.

`directives` shows your controls as the host applied them: `paused`, `killed`, and recent `stops` with
the runs they reached. A stop is `in_effect` once all those runs have ended.

These are reports from the host, not live readings. An older control plane may refuse the newer
`health` fields or `parked_runs`. The host then leaves out `parked_runs` and sends only `code`,
`consecutive_failures`, `last_failure_at` and `undelivered_wakes` of `health`.

## Upgrading the agent host store

The host keeps its run logs, wakes and spend records in one store in its state directory. This release
moves that store from version 1 to version 2 when the service first opens it. There is no command to
run.

- The upgrade only adds tables. Existing rows are not changed, and parked runs continue afterwards.
- It happens in one transaction. If it fails, the store stays at version 1.
- An older, unversioned store is upgraded in the same step.

As before any upgrade, stop the service and copy its state directory first.

## Related pages

- [Hosted agents](hosted-agents.md): files, limits, wakes and tools
- [`tessera agent` commands](agent-cli.md)
- [Agent loop control: troubleshooting](agent-loop-troubleshooting.md): the pause, stop and kill routes
