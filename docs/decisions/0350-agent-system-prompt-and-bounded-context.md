# 0350 — Hosted agents: a versioned system prompt, described tools and a bounded request

## Status

Accepted; implemented, except the profile-load check listed under [Open items](#open-items).
It builds on the agent loop
([ADR 0203](0203-agent-loop-runtime.md)), live agents
([ADR 0256](0256-live-agents-supervisor-talk-surface.md)) and the model-facing tool schemas
([ADR 0340](0340-model-facing-tool-schemas-and-review-hold.md)). No schema migration.

## Context

- The worst case reserved for a model call was the flat per-call ceiling. With a run budget equal
  to that ceiling, a live run stopped after one call.
- The model got a goal and tool names, but no instructions on how a research round works, and
  most tools were described only as "read tool".
- Tool results and old turns were sent whole on every call, so a long run ended at the input limit.

The run log is replayed by recomputing digests. Anything added to what the model sees must
therefore be recorded, or reproducible from the record, and runs recorded earlier must still
replay.

## Decision

1. **The system prompt is versioned and recorded.** `SYSTEM_PROMPTS` maps a version to its text.
   A top-level run records the current `system_prompt_version` in its spec and keeps it when it is
   resumed. A released text is never edited (a test pins its hash); a change is a new version.
2. **A subtask inherits its parent's version**, including an older one, and including none: a
   parent recorded before versions existed has subtasks without a version. One run tree has one
   set of instructions, live, resumed or replayed.
3. **An unknown or malformed version fails closed** (`system_prompt_unknown`) before any call. A
   run started by a newer host is not continued under other instructions.
4. **Tools are described.** `TOOL_DESCRIPTIONS` in the tool registry says what each loop-callable
   tool is for. It is not part of the manifest or of a tool's digest, so an operator's copy of the
   manifest does not change. A run without a prompt version keeps the descriptions it was given.
5. **Descriptions are released with the prompt version.** They are inside every model call's
   `input_sha256`, so a wording change would break replay of runs recorded before it. A test pins
   their hash per prompt version. There is one version today and no per-version lookup; the first
   change of wording must add one, so that older runs keep the older words.
6. **The digest covers the logged conversation, not the sent request.** `input_sha256` is over the
   whole messages in the log and the tool list. The Anthropic adapter may send less:
   - a tool result, or a refusal, above 16 KB is cut and marked `_truncated`; a refusal keeps its
     code;
   - when the request nears the input limit or the cost ceiling, older turns become one summary
     message. The goal and the latest turns stay, and turns are only dropped whole. Owner answers
     are all kept; if together they exceed 12 KB, long ones are cut and marked.

   Both steps are pure functions of the logged messages, the tools, the prompt and the profile.
   The log keeps every result and turn in full.
7. **The opening context is bounded** (notes and memory, 16 KB each) with markers for what was cut
   or left out. It is logged as sent, so replay reads it back.
8. **The worst case is estimated from tokens.** It is the estimated input plus a full
   `max_output_tokens_per_call` answer at the pinned prices, at most the per-call ceiling. The
   estimate assumes 1.5 bytes per token. That is a heuristic meant to err high, not a bound.
   The provider's counted preflight still enforces the per-call input and cost limits before
   anything billable is sent.
9. **A ceiling that cannot pay for a full answer is refused at build**
   (`call_ceiling_below_full_answer`). The preflight would refuse every call of such a profile, so
   the agent could never act. The `chem-researcher` template (8,192 output tokens, 50 cents a
   call) needs a pinned output price below about 6,100 cents per million tokens, and room beside
   that for its prompt, tools and conversation.

## Consequences

- Runs recorded before this change replay unchanged, with and without subtasks.
- If the estimate is too low for a call, a run can pass its budget by less than one per-call
  ceiling. Before, the reservation was always the ceiling and the run budget was a hard limit.
- The bytes actually sent are not digested in the log. They can be rebuilt only with the same
  clipping constants, profile and code.
- A host rolled back to a release without a run's prompt version ends that run as failed.
- A live profile whose ceiling cannot pay for a full answer now stops the agent host at startup,
  like any other refused profile, instead of starting an agent whose calls are all refused.

## Rejected alternatives

- **Giving a subtask the current version.** A replay re-creates the subtask, so the result would
  depend on the release doing the replay, and a resumed parent would mix two sets of instructions.
- **Descriptions as a manifest field.** Every operator would have to regenerate the manifest copy
  for a change of prose.
- **Clipping the log.** It would lose evidence that the receipts and replay depend on.
- **Counting tokens with the provider for each reservation.** It adds a network call to a step
  that is offline and deterministic.

## Open items

- `check_run_budget_ratio` refuses a run budget below two calls at the ceiling. `build` applies it
  only when it is given the run budget, and the supervisor does not pass one yet. The follow-up to
  the agent supervisor must call it when it loads a live profile; until then such a profile loads.
- A digest of the sent request in the model-call row would make the clipping auditable without
  re-running it.
