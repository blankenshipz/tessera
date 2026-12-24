# 0203 — Agent loop runtime: an open tool-calling loop, guards, an append-only run log, replay, sub-budgets, owner questions and kill switches

## Status

Accepted. Builds on [ADR 0201](0201-agent-tool-registry.md) (tool registry, preview/commit,
`as_of_cursor`) and adapts [ADR 0089](0089-mcp-agent-loop-pause-and-status.md) (pause marker).
No control-plane migration: the run log lives in the reasoning store, and the per-run stop, the
project kill flag, owner questions and owner answers are rows in the existing `events` table.
**The only provider that runs is the scripted fake.** The Anthropic adapter is wired but not
enabled, and the reasoning service stays not admitted and not enabled live. No approval path,
budget policy, delegation rule, receipt, runner or provider integration changes.

## Context

The first agent design was a fixed pipeline of domain phases. An agent that decides its own next
step needs a different shape: a loop that offers tools, runs what the model asks for at the tool
boundary and feeds the results back, with every safety property either at that boundary (ADR
0201) or a property of the run (steps, cost, time, stop). The reasoning runtime already has the
pieces (spend reservation, the turn loop with park and restore, the catalog pin, the admission
marker); this record generalises them rather than adding a second runtime.

## Decision

1. **The loop** (`tessera_agent.agent_loop.AgentLoop`). Each step assembles the conversation (the
   goal, the project's memory and recent program notes, each marked `untrusted`, then the log),
   asks a `ModelProvider.step(messages, tools)` for text or tool calls, runs every tool call at
   the tool boundary through the run's pinned `RunToolset`, logs each result and repeats. Final
   text ends the run `completed`. The loop has no domain phases and never inspects a tool's
   meaning. A refusal (registry, server or loop) returns to the model as a tool result
   `{refusal: {code, detail}}` and is logged with its code; the run goes on.
2. **Routing is decided by the manifest entry, never by the model** (ADR 0201 point 6). A
   `preview_commit` tool goes only through `.../preview` and then `.../commit`, with the preview
   digest and an idempotency key derived from it; a cursor-capable read only through `.../read`,
   whose echoed cursor (body or `X-Tessera-Cursor` header) is logged. The loop's `ToolRouter`
   refuses the ordinary route for both (`preview_required`, `invalid_request`), whatever the
   entry lists as its path. A `cursor_unsupported` warning (from the run's toolset at start, or
   on a read's answer) is logged as a note, not a failure. A `self_approval` (or
   `self_approval_undeterminable`) refusal is logged with code `escalation` (the decision goes to
   a person) and reaches the model unchanged. Every control-plane call carries the run's
   identity in `X-Tessera-Agent-Run` and `X-Tessera-Agent-Run-Root` (the root of its run tree,
   its last ancestor), set by the executor from the run state, never from the model's
   arguments; `start(..., delegation_id=...)` pins the run to an owner delegation the control
   plane verifies (ADR 0201 point 5), recorded in the run spec.
   Before a commit is sent, a durable `commit_intent` row records its idempotency key and
   preview digest. The loop never judges a preview stale by its own clock: the server checks
   the key before the 15-minute expiry, so only a server `preview_expired` (returned only for a
   key it never committed) leads to a fresh preview and a fresh key, once. `self_approval`,
   `preview_used` and every other refusal are results the model sees.
3. **Guards** are run properties checked before every model call and before every tool call and
   commit, in a fixed order: global kill, per-run stop (also the parent's, for a subtask), an
   unreadable signal source (treated as a stop), wall clock (active time, excluding time waiting
   for the owner), step budget (the run's own model calls plus its subtasks' steps, reserved and
   then charged) and cost budget. Cost is model spend plus tool `cost_cents`; each
   model call's worst case is reserved through `SpendLedger` before it is sent and settled (or
   released when nothing was sent) after it. Stuck detection fires on N identical
   `(tool, input_sha256)` calls or on M steps with no output digest not seen before. A hosted
   run that may wait for campaigns (ADR 0256) is exempt from the first rule for a wait that
   parked and for the campaign status reads; the second rule still bounds the reads.
4. **States.** Terminal: `completed`, `budget_exhausted`, `step_limit`, `stopped`, `killed`,
   `failed` (with a code: `wall_clock`, `stuck`, `catalog_digest_mismatch`,
   `provider_script_exhausted`, ...). Not terminal: `running`, `waiting_owner`,
   `waiting_campaign` (hosted runs only, ADR 0256).
5. **The run log** (tables in `remote_reasoning_store`, access in `agent_run_log`). `agent_runs`
   holds each run's immutable spec (goal, allowlist, catalog digest, limits, provider, parent,
   depth). `agent_run_events` rows carry run id, parent run id, seq, kind (`model_call`,
   `tool_call`, `refusal`, `guard`, `state`, `note`), tool name, phase, input and output digests,
   `as_of_cursor` in and out, preview digest, idempotency key, model-call receipt id, cost, refusal
   code, state, code and time. Bodies (the context, model outputs, tool results, owner answers)
   are stored once in `agent_run_bodies` under their own sha256. Each row's hash covers its fields
   and the previous row's hash, the first chaining the spec's digest, and `agent_run_heads`
   records each new head (seq and hash) in the same transaction, so an edited, removed,
   reordered or cut-off row, or an edited body, fails verification even if someone dropped the
   triggers. A run is verified before it is resumed.
   Triggers refuse UPDATE and DELETE on every run-log, note and memory table.
6. **Resume** folds the verified log into the run's state. A logged tool result is never
   re-executed. A logged `commit_intent` without a logged result is re-sent with the SAME key and
   preview digest, whatever its age, so a commit that already ran returns its first result and
   one that never arrived runs once (unless the run is closed out because its parent ended:
   see Consequences). The fake provider picks its
   answer by the number of model turns already in the conversation, so it resumes in place.
7. **Replay** (`replay(store, run_id, registry)`, `tessera agent-run replay`) verifies the log,
   then re-drives the run and its subtasks in a scratch store from the logged model outputs
   against the logged tool outputs (guards, owner answers and expiry decisions come from the
   log) and asserts every row's digests, cursors, costs and codes match. Nothing is executed. A
   divergence raises `ReplayMismatch`; an altered log raises `RunLogCorrupt`.
8. **Loop tools.** `write_note` follows the preview/commit contract in process, with the same
   `WriteNoteAdapter` and digest function as the control plane, over notes appended to the run
   log's store. `write_memory` appends a new version of a project key, idempotent by key. Notes
   and memory are run- or project-scoped, append-only and returned with `untrusted: true`.
   `spawn_subtask` creates a child run whose allowlist is `RunToolset.narrow` of the parent's
   (never wider, never `decide_delegated`, no further spawning: depth 1), whose budget and steps
   must fit the parent's remainder and are reserved at once (a logged note), whose wall clock is
   the parent's remainder, and whose guards include the parent's stop. The child's own guards
   enforce its sub-budget and steps; the parent is charged the child's actual spend (an overrun,
   such as a settled call above its worst case, is charged in full and logged as
   `subtask_over_budget`) and the child's actual steps. `ask_owner` records a question (in the
   log and, with a control plane, through the questions route), and the run parks
   `waiting_owner`. An answer resumes it as data, never as a grant; an unanswered question ends
   the run `stopped` after a TTL. The loop process never holds the owner credential.
9. **Kill switches.** A per-run stop: `POST /projects/{id}/agent-runs/{run_id}/stop` (a person,
   or an agent credential with `loop:pause`) or `tessera agent-run stop`. A global kill: the ADR
   0089 marker file (fail closed: present, unreadable or parentless means engaged), plus an
   owner-only project flag `POST /projects/{id}/agent-loop/kill` (cleared only by the owner's
   `.../kill/clear`). There is no tool that lifts a kill: the operator removes the marker. The
   run records *observing* a stop or kill as a `guard` row carrying the request's reference
   (`control:<cursor>`, `local:<seq>` or `marker`), so "requested" and "observed" are separate
   facts. `tessera_pause_agent_loop` engages the same marker, and `tessera_agent_loop_status`
   reports it and, with `--agent-run-store`, each run's state and stop requested/observed.
   Owner answers use `POST /projects/{id}/agent-runs/{run_id}/questions/{qid}/answer` (owner
   only); a run reads stops, the kill flag and answers from `GET .../signals`.
10. **Providers.** `ModelProvider.step(messages, tools) -> {text | tool_calls, usage, cost,
    model_call_receipt_id}`. `FakeProvider` plays a scripted list deterministically and raises
    `ScriptExhausted` (the run ends `failed`) when it runs out; its receipts are `fake:` ids and
    its runs are labelled synthetic. `AnthropicLoopProvider` is built only when the reasoning
    admission marker is present, safe, a recorded reference, unexpired and for the project, and
    the model's tier is admitted; the transport must be passed in; and `step` refuses
    `provider_not_enabled` unless built with `live=True`, which nothing in this tree passes.
11. **Owner CLI.** `tessera agent-run start --fake-script FILE` (fake only), `list`, `show`, `log`
    (verifies first), `stop`, `answer`, `kill` and `replay`, over a private state directory.

## Consequences

- Removing the loop weakens no check: every guardrail stays at the tool and API boundary.
- A run, or any run of its tree, cannot approve what the tree proposed: the delegated approval
  refuses `self_approval` by principal and by root run (ADR 0122 point 7), and only a run pinned
  to a verified delegation is offered the tool at all. The run identity is the loop host's
  claim, sufficient against the model; a hostile loop host holding several credentials is out
  of scope until runs get run-bound credentials.
- Follow-up (owner by principal): the route-access table that decides owner access from the
  authenticated principal must classify `POST .../agent-loop/kill`, `.../kill/clear` and
  `.../questions/{question_id}/answer` as `owner`, `POST .../agent-runs/{run_id}/stop` and
  `POST .../questions` as `propose`, and `GET .../questions` and `GET .../signals` as `read`.
  Until it is on the branch, kill, clear and answer accept any human project member, not only
  the owner, and any agent with `loop:pause` can stop any run of the project, post questions
  under any run id and read every run's answers. The questions and signals routes are to be
  bound to the calling run once a run-bound principal exists.
- Subtask close-out. A parent that ends for good (any terminal state, including a guard that
  trips on resume, such as the wall clock after crash downtime or a stop or kill observed
  before the pending `spawn_subtask` call runs again) while it still holds a subtask
  reservation first closes that child out, then logs its own terminal row (so a crash part-way
  leaves the parent non-terminal and the next resume finishes the close-out). A child that is
  not terminal gets a `guard` row `parent_ended` (observing the parent's id, state and code) and
  ends `stopped`/`parent_ended`; no model call, tool call or commit re-send is started in it.
  The spawn call then gets its result row with the child's actual spend and steps, which
  replace the reservation in the parent's totals (`subtask_over_budget` still applies). A child
  that never started settles at zero; one already terminal settles as it ended. A child's
  logged `commit_intent` without a result is **not** re-sent at close-out (that could make a
  new effect after a stop or kill): its idempotency key and preview digest are recorded as
  `unresolved_commits` in the child's guard row and in the spawn result, so the server holds at
  most the one commit sent before the crash and the owner can reconcile it by key. That
  commit's tool `cost_cents`, never logged, is not in the parent's totals; the child's committed
  effects with logged results stay in its verified log and its model spend in `SpendLedger`.
  Replay re-drives a closed-out child up to its recorded `parent_ended` guard.
- A trip is idempotent in the log. The `guard` row records the terminal state it leads to; a
  guard row without a terminal row after it (the process died after the trip, for example part
  way through a close-out) is finished as recorded on the next resume: the parent's or child's
  close-out continues from where it stopped, and no second `guard` row is written in either, so
  replay verifies a run that crashed at any point of the close-out. Any run (top level or
  subtask) whose guard trips while it holds a commit intent without a result records it as
  `unresolved_commits` in the guard row, and the close-out never re-sends it; `agent-run show`
  lists the unresolved commits of the run and its subtasks. One later exception, for submits
  only: 16 minutes on, when the preview has expired, the host repeats the request with the same
  key. The control plane can then only return the first result or refuse, so this cannot create
  a campaign ([reliability](../agent-reliability.md#a-submit-whose-answer-was-lost)).
- Not covered (follow-ups): a parent that went terminal under an earlier version keeps its
  reservation (totals overstate spend and steps; caps still hold), and a child that crashed
  between its run row and its first log row closes out correctly live but does not replay
  (replay logs a context note where the recorded log has the guard).
- Follow-up before any live provider: a crash between a provider request and its `model_call`
  row asks the model again on resume. The fake provider is unaffected; enabling the Anthropic
  adapter needs a "model call sent" intent row, or a ledger rule for settling a reservation
  re-used for the same `(run, seq)`.
- The control plane's `POST /agent-tools/toolset` lists the loop-only tools as unavailable (it
  mounts no handler for them), so a loop host builds its toolset from its own registry with
  `mount_loop_tools`; a shared digest across both views needs the registry to treat loop-only
  entries as served by the loop.
- The run log holds model outputs and tool results in a private store; the platform event log
  holds only stop, kill, question and answer records.
