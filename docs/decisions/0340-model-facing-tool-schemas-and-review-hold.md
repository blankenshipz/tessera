# ADR 0340: The model gets a compact copy of the tool schemas; a review hold is released only on a definite refusal

## Status

Accepted. No schema change and no migration. Builds on
[ADR 0339](0339-loop-tool-argument-schemas.md) (loop tool argument schemas) and on the
review-job budget hold that hosted agents take against `model_cents_per_day`
(`agent_policy.PolicyToolExecutor.submit_review`).

## Upgrade, mixed versions and rollback

- **Restart.** The agent host only (`tessera-agents.service`). The manifest, its `spec_sha256`
  values and the catalog digest that `check_toolset` compares are unchanged, so the host and
  control plane need no coordinated deploy.
- **Rollback.** The previous host sends the full schemas again and releases a review hold on
  any refusal except a transport failure. No stored data depends on either change.

## Context

ADR 0339 made every loop-callable `input_schema` flat and self-contained. That is correct, but
the loop sent each schema to the model unchanged on every call. `tessera_submit_campaign` and
`tessera_validate_campaign_spec` each inline 47 campaign-spec definitions (about 42 KB each), so
the chem-researcher tool list grew to 95,876 bytes per model call, compared with about 5 KB
before. The profile's per-call and per-run caps would be spent mostly on repeated schema text.

Separately, the review-job hold was released on every refusal except
`tool_transport_failed`. The executor turns every HTTP status of 400 or above into a refusal,
so a 5xx (including a proxy 502/504) or a 500 returned after the job's transaction committed
released the budget of a job that may exist.

## Decision

1. **The manifest stays authoritative.** `input_schema` in the manifest and registry is
   unchanged and remains the contract that ADR 0339's tests check. Calls are validated by the
   control plane's Pydantic models and the agent policy. Neither the loop nor the control plane
   validates arguments against the JSON schema it offers.
2. **The model's copy** (`tessera_agent.model_tool_schemas.model_tools`, used by the loop for
   every model step) is built deterministically from the offered specs:
   - Annotation-only keywords (`title`, `examples`, `$comment`) are dropped. Instance data
     (`default`, `const`, `enum`) and properties named `title` are kept.
   - A schema that is still larger than 4,096 compact bytes is rendered as a type notation in
     the tool description, with a short legend. The notation covers every definition, field,
     requiredness, default, description and constraint the schema states: types, `const`,
     `enum`, `pattern`, `format`, length, value, item and key-count bounds, `uniqueItems`,
     `additionalProperties`, `patternProperties`, `anyOf`/`oneOf` (with its discriminator) and
     `allOf`. Its `input_schema` keeps the same top-level properties, `required` and
     `additionalProperties`, and names each property's type in the notation.
   - A keyword the renderer does not know keeps the JSON schema, so nothing is lost silently.
   - A large tool whose full schema is identical to that of a tool earlier in the same list
     (`tessera_validate_campaign_spec` after `tessera_submit_campaign`) states that it has the
     same shape instead of repeating the notation. A tool offered alone carries its own
     notation.
3. **The review hold fails closed.** `ToolOutcome.http_status` carries the control plane's status
   for a refusal answer. The model never sees it, and the refusal codes are unchanged. A hold is
   released only when no job can exist: a 4xx status other than 408, 409 and 429. It stays in
   place for:
   - transport failures;
   - every 5xx;
   - 408 and 429;
   - 409, which an idempotent replay or an in-flight request under the same key may return
     while the job exists;
   - any refusal without an HTTP status. Such a refusal may come from another executor or from
     a local check, and the host cannot reliably tell those apart from an uncertain remote
     answer.

   A replay under the same idempotency key finds the live hold and does not take a second one;
   a release always closes the reservation at `seq - 1`. A review job's budget is read only
   from the top-level `budget_cents`, and arguments that carry a `body` key are refused
   (`agent_cap_model_day`).

## Consequences

- The chem-researcher tool list sent to the model shrinks from 95,876 to about 31,000 bytes.
  `tessera_submit_campaign` goes from 42,045 to about 20,000 bytes and
  `tessera_validate_campaign_spec` from 42,049 to about 500. `tests/test_model_tool_schemas.py`
  bounds the list at 40,000 bytes and checks the following:
  - the stripped JSON schemas accept and refuse exactly what the full schemas do;
  - every definition and constraint appears in the notation;
  - the loop sends this list unchanged on every step.
- The model reads the campaign spec shape from the notation rather than from JSON Schema. The
  control plane remains the judge: `tessera_validate_campaign_spec` gives the exact refusals.
- A review job refused with 409 by the review policy (`destination_not_enrolled`,
  `input_not_found`, ...) keeps its hold until the UTC day ends. This over-counts the agent's
  daily model spend and never under-counts it. Releasing those holds safely would need the
  control plane to mark a refusal as "no job created", which is not part of this decision.
- Prompt caching of the tool block is not enabled. It would reduce cost further but changes how
  model calls are priced and accounted for.
