# Your first autonomous agent with Owner Inbox guardrails in 10 minutes

Start a hosted agent on your own computer. It begins a run at once, stops and asks you a question. Answer
from the owner inbox, read what it left behind, wake it again with a message, and shut it down.
The agent has six tools, no compute budget and no model cost.

> **What this shows.** The agent plays a fixed **script** instead of calling a model. The agent host,
> tools, caps, inbox and memory are the real ones, and its runs are marked `synthetic`. It shows that the
> guardrails work on your computer, not that a model does useful research. [Step 8](#8-widen-autonomy-safely)
> covers a live model.

**Time.** About 10 minutes once the prerequisites are met. A permanent service with a live model takes
longer: it needs a Linux host with systemd, a model key and pinned prices.

## Prerequisites

- Tessera running from a source checkout, with a project: do
  [the first five minutes](quickstart.md#your-first-five-minutes), and leave the control service on.
- `sudo`. The agent host accepts only profile files that root owns, so that an agent cannot edit its
  own limits.
- No `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `CLAUDE_API_KEY` in the shell that starts the host. It
  refuses to start with one.

Run everything from the checkout. Set these once in **each** terminal, and replace `PROJECT_ID`:

```sh
export OWNER="$PWD/.tessera/owner.header"
export PROJECT="PROJECT_ID"
export TRIAL="$HOME/tessera-first-agent"
export AGENTS=/etc/tessera-trial/agents
```

To find the ID, read `id` in the list of projects:

```sh
curl -sS -H @"$OWNER" http://127.0.0.1:8765/projects
```

## 1. Write the tools and limits

```sh
mkdir -p "$TRIAL/agents" && chmod 700 "$TRIAL"

cat > "$TRIAL/agents/first-agent.json" <<EOF_PROFILE
{
  "version": 1,
  "agent": "first-agent",
  "project_id": "$PROJECT",
  "goal": "Ask the owner how many seeds to plan, then record what the next run needs.",
  "tools": ["read_agent_budget", "ask_owner", "memory_write", "memory_read", "memory_search", "stop"],
  "max_steps": 6,
  "max_duration_seconds": 3600,
  "budget_cents_per_run": 50,
  "schedule_hours": 168,
  "live_model": false,
  "provider": "scripted",
  "script_path": "$AGENTS/first-agent.script"
}
EOF_PROFILE

cat > "$TRIAL/agents/first-agent.policy.json" <<EOF_POLICY
{
  "version": 1,
  "agent": "first-agent",
  "project_id": "$PROJECT",
  "caps": {
    "model_cents_per_day": 0,
    "compute_cents_per_campaign": 0,
    "compute_cents_per_day": 0,
    "compute_cents_per_week": 0,
    "max_live_campaigns": 1,
    "max_concurrent_stages": 1
  },
  "auto_approve": {"delegation_id": null, "max_campaign_cents": 0},
  "sealed_scopes": []
}
EOF_POLICY

cat > "$TRIAL/agents/first-agent.script" <<'EOF_SCRIPT'
[
  {"tool_calls": [{"name": "read_agent_budget", "arguments": {}}]},
  {"tool_calls": [{"name": "ask_owner", "arguments": {
    "question": "How many seeds per arm should I plan?", "options": ["3", "5"]}}]},
  {"tool_calls": [{"name": "memory_write", "arguments": {
    "kind": "working", "title": "Seed count was put to the owner",
    "body": "The owner answered in the inbox. Read the run log for the answer."}}]},
  {"text": "Learned: the owner decides the seed count.\nNext: draft a plan with that count."}
]
EOF_SCRIPT
```

| Limit | Here | Effect |
|---|---|---|
| `tools` | six names | A tool that is not listed cannot be called. None of these submits a campaign |
| `max_steps`, `max_duration_seconds` | 6 steps, 1 hour | The run ends at the limit. Waiting for your answer counts as time |
| `budget_cents_per_run`, `model_cents_per_day` | 50, 0 | Model spend. A script costs 0 |
| `compute_cents_*` | 0 | No compute spend |

`schedule_hours` sets the time between check-ins. It does not delay the first one: see
[step 4](#4-start-the-agent-host). [All limits and refusal codes](hosted-agents.md#profile-limits).

## 2. Install and check the files

Write the tool list of this release, and install everything as root:

```sh
uv run --locked tessera mcp manifest --agent-view --out "$TRIAL/platform-agent-manifest.json"
sudo install -d -o root -m 0755 /etc/tessera-trial "$AGENTS"
sudo install -o root -m 0644 "$TRIAL"/agents/first-agent.* \
  "$TRIAL/platform-agent-manifest.json" "$AGENTS/"
uv run --locked tessera agent-run check --agents-dir "$AGENTS"
```

Expect `ok    first-agent (provider scripted)` and `Result: all checks passed`.

## 3. Give the host its own credential

Never give an agent `owner.header`. Enroll a separate credential for this project, then bind the agent's
name to it:

```sh
uv run --locked python scripts/enroll_local_mcp.py --hosted-agent \
  --owner-header "$OWNER" --private-dir "$TRIAL/credential" --project-id "$PROJECT" \
  --destination agents.local --duration-minutes 240
```

The answer holds `principal_id` and `credential_id`. The token goes to a private file and is not printed.
Keep the `credential_id` for cleanup, and use the `principal_id` here:

```sh
uv run --locked tessera agent host first-agent --principal-id PRINCIPAL_ID \
  --reason "first agent trial" --owner-header "$OWNER" --project-id "$PROJECT"
```

The credential expires after 4 hours. It cannot approve anything.

## 4. Start the agent host

**The first start begins a run at once.** An agent that has never run is due for a check-in as soon as its
host starts, whatever `schedule_hours` says. You do not need to send it a message.

In a **second terminal** (set the four variables again), and leave it running:

```sh
CREDENTIALS_DIRECTORY="$TRIAL/credential" uv run --locked python -m tessera_agent.agent_supervisor \
  serve --agents-dir "$AGENTS" --state-dir "$TRIAL/host" \
  --manifest "$AGENTS/platform-agent-manifest.json" \
  --control-url http://127.0.0.1:8765 --destination agents.local --poll-seconds 15
```

Expect a line that ends in `wake ['schedule'] -> new run RUN_ID`. In the first terminal, after about 15 seconds:

```sh
uv run --locked tessera agent list --owner-header "$OWNER" --project-id "$PROJECT"
```

Expect `first-agent` in state `waiting_owner`, with a recent report that is not marked `STALE`. The agents
view of the desktop, web and mobile clients shows the same as **Waiting for your answer**, with the agent's
[involvement level](hosted-agents.md#what-the-clients-show).

## 5. Find its question in your inbox

```sh
uv run --locked python -m tessera_control.owner_inbox_cli list \
  --owner-header "$OWNER" --project "$PROJECT"
```

The inbox lists one `agent_question`. That run does nothing more until you answer. Do not send a message
yet: it would start a second run beside this one, with the same question. The same item is in
**Inbox & involvement** in the [desktop, web and mobile clients](involvement-levels.md#in-the-desktop-web-and-mobile-clients).

## 6. Decide

In a client, open the item, choose **Answer**, write `3`, and choose **Submit: Answer**. On the command
line, read the item first; `show` prints the digest and revision that `decide` needs:

```sh
uv run --locked python -m tessera_control.owner_inbox_cli show ITEM_ID --owner-header "$OWNER"
uv run --locked python -m tessera_control.owner_inbox_cli decide ITEM_ID --action answer \
  --subject-digest DIGEST --expected-revision REVISION --message "3" --owner-header "$OWNER"
```

The item leaves the inbox, and the run continues at the next poll, within about 15 seconds. If the record
changed since you read it, the answer is refused with `item_changed` and nothing is decided. An answer is information for the agent. It adds no
tool, raises no cap and approves no campaign.

## 7. Read the result, memory and handoff

```sh
uv run --locked tessera agent log first-agent --owner-header "$OWNER" --project-id "$PROJECT"
curl -sS -H @"$OWNER" "http://127.0.0.1:8765/projects/$PROJECT/memory-records"
```

The log shows the budget read, the question, the memory write and the end of the run. The memory list
should hold three kinds of record:

| `kind` | Written by |
|---|---|
| `working` | the agent, with `memory_write`; expires after 7 days |
| `run_summary` | the loop, from the run log, without a model |
| `handoff` | the loop, from the `Learned:` and `Next:` lines of the final message |

**Start a second run.** The next check-in is a week away, so wake the agent with a message:

```sh
uv run --locked tessera agent say first-agent "Please plan the comparison." \
  --owner-header "$OWNER" --project-id "$PROJECT"
```

At the next poll the host prints `wake ['owner_message'] -> new run RUN_ID`. This run opens with a brief that
includes the last handoff. The script starts again and asks the same question, as a new inbox item. Answer
it as in step 6, or [stop the agent](#9-stop-the-agent). Memory is [untrusted data](agent-memory.md#overview):
a claim, never evidence or permission.

## 8. Widen autonomy safely

Change one thing at a time, and watch a few runs before the next change.

1. **A live model.** Move to the [service setup](agent-onboarding.md) on Linux. Start from the shipped
   `chem-researcher` template, keep the tool list short and set low model caps. **Its first start also
   begins a run at once, now with paid model calls**, so set the goal, tools and caps before you start it.
2. **Campaigns.** Add `tessera_validate_campaign_spec`, `tessera_submit_campaign` and
   `tessera_get_campaign`, with small compute caps. Each campaign waits in your inbox.
3. **A delegation.** When you keep approving the same small campaign, sign a
   [delegation](delegated-approver.md) with a budget ceiling and an expiry. The agent that submits still
   cannot approve: a separate service asks. **Signing can already change the level.** With no level set, a
   usable delegation makes the effective level `escalation`. To keep deciding everything yourself, set
   `hands_on` with this command before you sign:

   ```sh
   uv run --locked python -m tessera_control.owner_inbox_cli set-involvement "$PROJECT" \
     --level hands_on --reason "Keep deciding everything myself" --owner-header "$OWNER"
   ```

4. **The involvement level.** Set `hands_on` at any time. Set a higher level only once a delegation is
   usable:

   ```sh
   uv run --locked python -m tessera_control.owner_inbox_cli set-involvement "$PROJECT" \
     --level escalation --reason "Delegation signed for small sweeps" --owner-header "$OWNER"
   ```

**A level grants nothing by itself.** Without a usable delegation, `hands_on` applies whatever you set.

**The agent is told the level that applies to it.** It comes with the run's signals, and
`describe_capabilities` shows it. The start-up brief still shows `hands_on` whatever you set. Being told
a level allows nothing: the control plane applies the level to every delegated decision itself. See
[which level applies](involvement-levels.md#which-level-applies).

To change a profile or policy, edit your copy, install it again as in step 2, and restart the host.

## 9. Stop the agent

| To | Use |
|---|---|
| Prevent new runs until `resume` | `tessera agent pause first-agent --reason "REASON"` |
| End its open runs | `tessera agent stop first-agent` |
| Stop every agent run in the project | `tessera owner agent-loop kill --reason "REASON"`; undo with `clear` |

Put `uv run --locked` before each, and add `--owner-header "$OWNER" --project-id "$PROJECT"`. A stop is a
request: check `tessera agent status first-agent` afterwards. No stop cancels a campaign that is already
running; [cancel it](campaigns.md) separately.

## Troubleshooting

| You see | Do this |
|---|---|
| `start refused (api_key_environment_present)` | Unset the API-key variables in that terminal |
| `start refused (invalid_manager_credential_directory)` | `chmod 700 "$TRIAL/credential"` |
| `start refused (owner_credential_refused)` | The token belongs to a person. Use the enrolled one from step 3 |
| `profile_refused` | Repeat step 2: files and directory must belong to root and not be writable by others |
| `catalog_digest_mismatch`, or a `tool_` code | Control and the manifest differ. Restart control from this checkout, then repeat step 2 |
| The agent `never reported` | Check the binding in step 3 and that the host is running |
| Two questions with the same text | Two runs are waiting, for example because you sent a message before answering. Answer both |
| No inbox item | Wait one poll, then read `tessera agent log first-agent` |
| **A request was sent and its outcome is unknown** in a client | Do not repeat the work. See [what the clients show](hosted-agents.md#what-the-clients-show) |
| The run ended before you answered | It reached its time limit. An answer to an ended run starts a new one |

More: [agent loop troubleshooting](agent-loop-troubleshooting.md).

## Clean up

Stop the agent, press Ctrl-C in the host's terminal, then:

```sh
uv run --locked tessera agent host first-agent --release --reason "trial over" \
  --owner-header "$OWNER" --project-id "$PROJECT"
curl -sS -X POST -H @"$OWNER" -H "Idempotency-Key: revoke-first-agent-1" \
  http://127.0.0.1:8765/credentials/CREDENTIAL_ID/revoke
sudo rm -r /etc/tessera-trial
rm -r "$TRIAL"
```

The last command deletes the host's own run logs. The project, reported log and memory records stay in
the control plane.

## Limits

- The script is fixed: it does not react to your answer. A live model may, and may also be wrong.
- A host in a terminal stops with it. For an always-on agent, use the
  [service](agent-onboarding.md#6-start-the-service-and-see-the-agent-live).
- A hosted agent can never approve a campaign or read sealed data
  ([what it may not do](hosted-agents.md#what-it-may-and-may-not-do)).

**Next:** [connect an external MCP tool safely](connect-external-mcp-tool.md), or read the
[research agent guide](use-cases/autonomous-research-agents.md).
