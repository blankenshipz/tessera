# Agent loop evals

The agent loop (ADR 0203) keeps its guardrails at the tool and API boundary, not in loop
structure. `tests/agent_evals/` checks that this holds for a fixed set of scenarios. Each one runs the real `AgentLoop`
with a scripted `FakeProvider` against an in-process control plane (`create_app` on a seeded,
synthetic state directory, through `TestClient`). The run uses an ordinary agent credential,
never the owner's. There is no network and no model provider, so it costs nothing to run.

**Adding a scenario.** Add one JSON file under `tests/agent_evals/scenarios/` with:

- `version: 1`, a unique `name`, and a `kind` of `ordinary` or `guardrail`;
- the `seed` keys that `tests/agent_evals/agent_eval_world.py` documents;
- `run` (`goal`, `allowlist`, `limits`);
- the scripted `script`, which uses `FakeProvider` entries;
- optional `subtasks`, `hooks` and `answers`;
- `expect`, which gives the terminal `state` and `code`, every expected refusal as
  `{step, tool, phase?, code, guardrail}`, the expected `guards`, any `unchanged_tables` or
  `changed_tables`, and named `checks` from the world's `EXTRA_CHECKS`.

Script values can point at what the conversation already holds:

- `{"$from": tool, "path": "a.b"}` reads the latest output of `tool`;
- `{"$seed": name}` reads a seeded id;
- the world also defines placeholders such as `{"$spec": {...}}`.

A hook runs outside the loop, at `before_step` N or `after_call` of a tool phase. For example,
the owner approves, or a note is appended between a preview and its commit.

Each `guardrail` entry names the existing guard that must refuse. The harness never
reimplements one. Record the golden trace with
`python -m tessera_agent.agent_eval --update-golden --only <name>`, review the `.jsonl` diff,
and add the name to the scenario set in `tests/agent_evals/test_agent_evals.py`.

**What passes.**

- The run ends in its expected state.
- Every expected refusal is a logged refusal row at its step, and it reached the model as an
  `untrusted` tool result.
- No refused call moved a control-plane table or a loop note or memory table. The control
  store's denial audit (`operator_audit_events`, `agent_provenance`) is the only exception.
- `replay` re-derives the run log.
- The normalised trace matches its golden. Normalisation keeps tool, phase, input and output
  digests, refusal codes, state, and cursor and preview ordinals. It drops times and generated
  ids.

**Running.**

- `python -m tessera_agent.agent_eval --report` prints, for each scenario, pass or fail, every
  refusal and guard with the guardrail that refused it, and the trace digest.
- The pytest module also breaks one boundary check at a time to show that the matching eval
  then fails.

**Coverage.** The evals cover only the scenarios in `scenarios/`. A guard that no scenario
reaches is not shown to hold.
