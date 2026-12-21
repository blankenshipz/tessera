# ADR 0339: A loop-callable tool's input schema is the run's exact argument shape

## Status

Accepted. No schema change and no migration. Narrows [ADR 0201](0201-agent-tool-registry.md)'s
manifest `input_schema` for loop-callable platform entries. Other entries, module manifests
and MCP tool schemas (`mcp_input_schema`, the MCP server's own listing) are unchanged.

## Upgrade, mixed versions and rollback

- **Regenerate.** `tessera mcp manifest --agent-view --out docs/agent-tools/platform-agent-manifest.json`
  (with the `mcp` extra). The entries' `spec_sha256` changes, so the agent host's copy of the
  manifest must match the control plane's version: `check_toolset` refuses a mismatched pair
  (`catalog_digest_mismatch`) before any model call, as it does for any catalog change.
- **Rollback.** The previous version's manifest and control plane together; no stored data
  depends on the shape.

## Context

Live end-to-end testing showed the agent-view manifest advertising, for every loop-callable
POST route, a route-description shape: `{"project_id": ..., "body": {...}}`. The loop never
sends that. `ControlToolExecutor.direct` fills path parameters by name (and binds
`project_id` to the run's own project, ignoring any value the model sent), sends the rest of a
GET as its query and the rest of any other call as the JSON body itself; the `read`, `preview`
and `commit` routes pass the arguments to the same models (`SubmitCampaign` for
`tessera_submit_campaign`, read by `agent_proposals.describe_request` as top-level `spec`). A
model following the manifest got a 422 (direct calls) or a refused preview, and the body
schema was only a `$ref` into the manifest's top-level `$defs`, which the model never
receives, so it could not see the nested fields at all.

## Decision

1. **Flat arguments.** For a platform route entry that is loop-callable, `input_schema` lists
   the path and query parameters and the JSON body model's fields at the top level, with the
   body model's `required` and `additionalProperties: false` when the model forbids extra
   fields. There is no `body` property. A loop-callable route whose body is not an object
   with fields, or whose fields clash with a parameter, fails manifest generation.
2. **Loop-bound parameters are omitted.** `project_id` (`LOOP_BOUND_PARAMETERS`) is never in a
   loop-callable schema: the executor binds it.
3. **Self-contained.** The definitions such a schema uses are inlined as its own `$defs`, so
   the schema the loop hands a model resolves on its own. The manifest's top-level `$defs`
   are unchanged.
4. **Agent-caller requirements.** Where both the agent host and the control plane refuse an
   agent call the route model admits, the schema states the stricter contract
   (`LOOP_AGENT_REQUIREMENTS`): `tessera_rerun_campaign` requires `budget_cap_cents` and
   `reason` and admits only `mode: failed_stages` (`agent_retry_mode`).
5. **Null query arguments.** A GET argument the model sends as `null` is omitted from the
   query (the parameter's absence), never sent as the text `null`.

Contract tests (`tests/agent_evals/test_loop_tool_input_schemas.py`) derive every
loop-callable route tool's expected arguments from the served FastAPI route's own dependant
and body model, check the committed manifest against them, and call each tool end to end
through the loop's executor with arguments that validate against the advertised schema.

## Consequences

The committed agent-view manifest grows (about 619 KB; the host reads up to 4 MiB, ADR 0338)
because the campaign spec definitions are inlined in `tessera_submit_campaign` and
`tessera_validate_campaign_spec`. The copy the loop sends to the model is compacted
([ADR 0340](0340-model-facing-tool-schemas-and-review-hold.md)); the manifest's schemas are not.
The program-document entries (ADR 0201) stay declared
`{"type": "object"}` and unavailable until their routes are mounted.
