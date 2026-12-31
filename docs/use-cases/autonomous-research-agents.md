# Autonomous research agents with human oversight

How to run reproducible machine-learning or research campaigns with an agent that Tessera hosts,
inside caps you set, with you as the point of escalation.

> **Status.** Developer alpha. Hosted agents are opt-in and tested with scripted or fake models. No
> live agent research result is claimed. An agent's reply is a claim; receipts and measurements are
> the evidence.

## Who this is for

- Research engineers who run the same kind of experiment many times and want an agent to propose and
  submit the next one.
- Small teams that need to show what ran, what it cost and who approved it.
- Anyone who has let an agent run experiments and could not reconstruct the result afterwards.

If you want to direct the work from an agent you already use, read the
[supervised loop](../supervised-loop.md) instead. This guide is about agents that Tessera runs.

## The scenario

You have a baseline and a question: *does one change to the training recipe improve validation loss on
the same data and the same evaluation?* You want three arms, three seeds each, and a second round if
the first is promising. You do not want to submit nine jobs by hand, and you do not want an agent to
spend money or change the question without you.

| Step | The agent | You | The platform |
|---|---|---|---|
| Plan | Drafts a campaign spec | Set the question and success criterion | Checks the spec and digests it |
| Approve | Waits | Approve one exact digest | Refuses anything but that digest |
| Run | Waits, or ends its run | Do nothing | Runs stages, retries, enforces budgets |
| Read | Reads its results and proposes a next step | Read the same numbers | Keeps the receipt |
| Decide | Asks when it is unsure | Continue, revise or reject | Records the decision and who made it |

## Prerequisites

| You need | Where |
|---|---|
| A running control service and a project | [Quickstart](../quickstart.md) |
| A worker, to run local container stages | [Worker deployment](../worker-deployment.md) |
| A container image for your workload, pinned by digest | [What a session submits](../campaigns.md#what-a-session-submits) |
| For the hosted agent: a Linux host with systemd | [Agent platform guide](../../deploy/remote-agent-platform/README.md) |
| For a live model: a model credential and pinned prices | [Service credentials](../service-credentials.md) |

You can do steps 1 and 2 with none of the agent setup, and step 3 with no model and no cost.

## Walkthrough

### 1. Try the loop on your computer, without a model

`tessera agent-run` runs the agent loop with a scripted fake model. It needs no control service, no
credential and no network, and its records are marked `synthetic`. This script asks one question and
then finishes:

```sh
cat > script.json <<'JSON'
[{"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Use 3 seeds?"}}]},
 {"text": "Done."}]
JSON
tessera agent-run start --state-dir ./runs trial-1 --fake-script script.json \
  --goal "Try the loop" --tool ask_owner
tessera agent-run show --state-dir ./runs trial-1
```

In a source checkout, put `uv run --locked` before each `tessera` command. The run stops in
`waiting_owner`, and `show` prints the command that answers the question and resumes the run, with
placeholders such as `ANSWER` to replace.
That is the pattern of everything below: the agent stops, you decide, the run continues.
[Agent commands](../agent-cli.md#tessera-agent-run-try-the-loop-on-this-computer) covers the rest.

### 2. Run one campaign yourself first

Do one campaign by hand before an agent does. It shows you what the agent will submit and what you
will be asked to approve.

1. Write down the question, the baseline and the success criterion before any result exists. The
   [tabular starter](../tabular-starter.md) is a small worked example on synthetic data.
2. Write a campaign spec: stages, pinned images, inputs by digest, metrics, a budget cap and stop
   rules. See [what a session submits](../campaigns.md#what-a-session-submits).
3. Submit it. This grants nothing and spends nothing:

   ```sh
   tessera campaign submit --owner-header FILE --project-id PROJECT \
     --spec spec.json --idempotency-key KEY
   ```

4. Read it back and approve the exact digest you reviewed:

   ```sh
   tessera campaign get --owner-header FILE --campaign-id CAMPAIGN
   tessera campaign approve --owner-header FILE --campaign-id CAMPAIGN \
     --expected-spec-digest DIGEST
   ```

5. Follow it in plain words, then read the numbers and the receipt:

   ```sh
   tessera campaign status --owner-header FILE --campaign-id CAMPAIGN
   tessera campaign results --owner-header FILE --campaign-id CAMPAIGN
   tessera campaign receipt --owner-header FILE --campaign-id CAMPAIGN
   ```

For arms and seeds, `tessera campaign wave-expand` shows every campaign that a template would produce,
without storing anything. Each campaign of a wave still needs its own approval; one approval for a
whole wave is not implemented. See [results digest and waves](../campaigns.md#results-digest-and-waves).

### 3. Give the agent a goal, tools and caps

A hosted agent is two files that the agent cannot change:

| File | Decides |
|---|---|
| Profile (`AGENT.json`) | The standing goal, the tool allowlist, run limits, the schedule and the model |
| Policy (`AGENT.policy.json`) | Spend and concurrency caps, sealed scopes and an optional delegation |

Start small. These caps do the most work:

| Limit | Field | What happens at the limit |
|---|---|---|
| Steps in one run | `max_steps` (24 by default, at most 64) | The run ends as `step_limit` |
| Model spend in one run | `budget_cents_per_run` (50 by default, at most 500) | The run ends as `budget_exhausted` |
| Model spend in one day | `model_cents_per_day` | Refused with `agent_cap_model_day` |
| Compute in one campaign | `compute_cents_per_campaign` | Refused with `agent_cap_campaign` |
| Compute in one day | `compute_cents_per_day` | Refused with `agent_cap_compute_day` |
| Campaigns and stages at once | `max_live_campaigns`, `max_concurrent_stages` | Refused with `agent_cap_concurrency` |

The caps only narrow. Project budgets, approvals and provider limits still apply after them. The
per-run model budget is checked against an estimate before each call, so a run can pass it by less
than one per-call ceiling. All fields are in [hosted agents](../hosted-agents.md#profile-limits).

For the first week, use the
[scripted provider](../decisions/0338-scripted-provider-for-hosted-agents.md): the real service, real
tools and real refusals, with no model and no model cost.

### 4. Check the setup, then start the service

Follow [set up and verify a hosted agent](../agent-onboarding.md). It checks your files, generates the
tool manifest and runs a read-only doctor:

```sh
tessera agent doctor --owner-header FILE --project-id PROJECT
tessera agent list --owner-header FILE --project-id PROJECT
```

The agent gets its own enrolled credential, never your owner file. A service that is given an owner's
or a person's credential refuses to start (`owner_credential_refused`).

### 5. Give it work

```sh
tessera agent say AGENT "Propose one comparison for the open question. Three seeds per arm." \
  --owner-header FILE --project-id PROJECT
tessera agent log AGENT --follow --owner-header FILE --project-id PROJECT
```

Your message wakes the agent. So do its schedule, your answers, and changes to its own campaigns. A
message is data: it cannot raise a cap, add a tool or approve anything.

The agent can validate and submit campaigns, wait for them, read their results, and pause or cancel
**its own** campaigns. It cannot approve, raise a budget, touch another principal's campaign
(`not_own_campaign`) or read sealed holdout data (`sealed_partition`). See
[what it may and may not do](../hosted-agents.md#what-it-may-and-may-not-do).

### 6. Be the escalation point

The [owner inbox](../owner-inbox.md) lists everything that waits for you: campaigns to approve,
questions, decision requests, proposed experiments and stuck campaigns. Higher risk comes first, and
the platform sets the risk, not the agent. Open **Inbox & involvement** in the
[desktop, web or mobile client](../involvement-levels.md#in-the-desktop-web-and-mobile-clients), or use
the command line:

```sh
python -m tessera_control.owner_inbox_cli list --owner-header FILE --project PROJECT
python -m tessera_control.owner_inbox_cli show ITEM --owner-header FILE
```

`show` prints the digest and revision that `decide` needs. If the record changed after you read it, the
decision is refused with `item_changed` and nothing is decided. Two habits help:

- **Read `agent_text` as a claim.** The agent wrote it. The item's own `risk` and `cost_cents` come
  from the platform.
- **Acknowledging is not deciding.** It marks the item as seen. The agent keeps waiting.

You can also answer questions directly:

```sh
tessera agent questions --owner-header FILE --project-id PROJECT
tessera agent answer RUN_ID QUESTION_ID "Yes, three seeds." --owner-header FILE --project-id PROJECT
```

### 7. Widen its autonomy, one signed rule at a time

By default you approve every campaign. When you find yourself approving the same small campaign again
and again, sign a [delegation](../delegated-approver.md): a budget ceiling, a per-run cap, the allowed
providers and an expiry at most 30 days ahead.

- The platform checks each campaign against the rule and records the decision with the delegation.
- A campaign outside the rule comes to your inbox.
- An agent still cannot approve its own work. A separate service, with its own credential, asks.
- Revoking the delegation ends the authority. Approvals already given stand, so cancel a campaign you
  no longer want.

`tessera delegations unattended-authority` shows what may run without you right now.

### 8. Pause, stop and look

| You want to | Use | It does not |
|---|---|---|
| Stop new runs of one agent | `tessera agent pause AGENT` | End a campaign |
| End its open runs | `tessera agent stop AGENT` | Cancel running campaigns |
| Hold one campaign | `tessera campaign pause` | Touch attempts already running |
| End one campaign | `tessera campaign cancel` | Confirm that work has stopped, until it is reconciled |
| Stop every agent of a project | The project kill flag: `tessera owner agent-loop kill` | Cancel running campaigns |

A stop request is not a confirmed stop. Read the state afterwards.
`tessera campaign pause`, `tessera campaign cancel` and `tessera owner agent-loop kill` need
`--reason`, and `tessera campaign cancel` also needs `--expected-revision` and `--idempotency-key`;
see the [CLI reference](../cli-reference.md). See
[agent loop troubleshooting](../agent-loop-troubleshooting.md).

## What gets recorded

| Record | Holds |
|---|---|
| Campaign spec | Every stage, image, input digest, metric, cap and stop rule, under one digest |
| Approval | Who approved which digest and when, or which signed delegation covered it |
| Receipt | Attempts, exit codes, inputs and outputs by digest, measurements and costs |
| Agent run log | Each step, tool call, refusal and cost, with the digest of each live model request |
| Inbox decision | What you were shown, what you chose and your message |

Failed, unknown and cut-short runs stay visible. A run that a guard ended is marked with a
`harness_code`: it was cut short, which is not a research result.

## What you decide

- The question, the baseline and the success criterion, before the first run.
- Which tools the agent has, and every cap.
- Each campaign, or the rule under which campaigns are approved for you.
- Whether the evidence is enough to continue, revise or reject.

Tessera compares recorded numbers. It does not decide that a method is sound.

## Limits

- The loop, caps and wakes are tested with scripted or fake models and an in-process control service.
  That does not show that a live model does useful research.
- One instance has one owner. The owner credential is a private file, not a login.
- Hosted runs submit campaigns one at a time. They can expand a wave as a dry run, not submit it.
- Cloud stages are refused until an operator configures a provider, and they cost money.
- Pinned inputs and images make a run repeatable. They do not make a nondeterministic workload
  deterministic; record seeds and tolerances yourself.
- [Bounded autonomy](../bounded-autonomy.md) sessions are something else: preparation plans that call
  no model.

## Next step

1. Run step 1 now. It needs only a checkout.
2. Follow the [quickstart](../quickstart.md), then run one [campaign](../campaigns.md) by hand.
3. Set up a scripted agent with [agent onboarding](../agent-onboarding.md) and answer its first question
   from the [owner inbox](../owner-inbox.md).

Is something missing for your workflow? [Contributing](../../CONTRIBUTING.md) explains how to propose a
change. Other guides: [quantitative trading research](quantitative-trading-research.md) and
[physical AI, materials and simulation](physical-ai-materials-and-simulation.md).
