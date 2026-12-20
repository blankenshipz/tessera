# ADR 0338: A hosted agent may run a scripted, zero-spend model

## Status

Accepted. No schema change and no migration. Narrows
[ADR 0256](0256-live-agents-supervisor-talk-surface.md)'s "any other profile's model steps are
refused `provider_not_enabled`" by one explicit profile choice; reuses
[ADR 0203](0203-agent-loop-runtime.md)'s `agent_eval.ScriptedProvider`.

## Upgrade, mixed versions and rollback

- **Restart.** The agent host only (`tessera-agents.service`).
- **Rollback.** The previous host refuses a profile that names `provider` or `script_path`
  (unknown profile fields), so a scripted agent is not hosted until its profile drops them.
  Profiles without them are unchanged.

## Context

Before this decision a hosted agent either called the live Anthropic model (`live_model: true`,
paid, needing the API key, model credential and admission marker) or had every model step
refused `provider_not_enabled`. Neither lets an operator exercise a deployed host end to end
(wake, tool calls, caps, proposal log, reports) at zero model spend.

## Decision

1. **Profile fields.** `provider` is optional: absent, `live_model` alone decides as before.
   When present it is one of `anthropic` (requires `live_model: true`), `disabled` (requires
   `live_model: false`) or `scripted`. Any other value is refused (`unknown_provider`).
   `script_path` is accepted only with `provider: scripted`, which requires it as an absolute
   path.
2. **Never beside a live model.** `provider: scripted` with `live_model: true` is refused at
   profile load (`scripted_provider_with_live_model`) and again where the provider is built.
3. **The script.** An owner-only regular file (the profile's ownership and mode rules, no
   links, at most 256 KiB) holding a JSON list of entries, or `{"script"|"responses": [...],
   "subtasks": {goal: script}}`. An entry is `{"text"}` or `{"tool_calls": [{"name",
   "arguments"?, "id"?}]}`. Arguments may name `{"$from": tool, "path": "a.b"}` (the latest
   output of that tool in the run's own conversation); `$seed`, `$result` and every other `$`
   key are refused, since the host has no eval world. The whole `arguments` object may not
   itself be a reference (`script_reference_unsupported`); a script nested past the checker's
   recursion is refused `script_too_deep`. A nonzero `cost_cents` or
   `worst_case_cents` is refused; every step costs 0. A bad script refuses the agent at
   `load_agent`, so the host does not start it.
4. **The provider.** `agent_eval.ScriptedProvider` with `provider_id` and `model`
   `scripted` and `synthetic: true` (the run is recorded synthetic), over a
   `SyntheticSpendControl` spend ledger. The start-up path for a scripted agent reads no API
   key, model credential or admission marker and does not import the Anthropic provider. The
   agent token, the credential guard and the manifest digest check are unchanged.
   A step whose `$from` cannot be resolved (the named tool has no output yet, for example
   because its call was refused over cap, or the path does not exist) raises
   `ProviderError("script_reference_unresolved", sent=False)`: the run ends `failed`, its
   zero reservation is released, and the next wake starts a new run. Before this, the
   resolver's own error escaped the loop, the run stayed `running` and every tick reported
   `tick_failed`.
5. **Guardrails unchanged.** A scripted run is an ordinary hosted run: `PolicyToolExecutor`,
   `AgentSpendLedger`, the run toolset, own-campaign checks, the proposal log, the
   self-approval refusal, the run log, reports, pause, stop and kill all apply. Only the model
   call is scripted. Each new run plays the script from its first entry.
6. **Manifest read ceiling.** The host's owner-only file read refuses, rather than truncates,
   a file over its limit (`the <file> is larger than N bytes`). Profiles and scripts keep
   256 KiB. The platform manifest (`--manifest`) gets 4 MiB (`MAX_MANIFEST_BYTES`): the
   agent-view export with the `mcp` extra installed, as on a real host, is 481,777 bytes, and
   the 256 KiB read cut it so `json.loads` failed and `tessera-agents.service` exited 78. A
   smaller export from an install without `mcp` (or a compact re-encoding) is not a fix: the
   former's catalog digests differ from a control plane that has `mcp`
   (`catalog_digest_mismatch`). Ownership, mode and link checks are unchanged.

## Limitations

- A script is fixed: it does not adapt to what a tool answered beyond `$from` references, and
  a run that outlasts it ends with the script exhausted.

## Tests

`tests/test_agent_supervisor_scripted.py`: profile refusals (live model, missing, relative,
untrusted, linked or invalid script, unknown provider, stray `script_path`); an owner message
starts a scripted run through `AgentSupervisor` that reads the program and budget, is refused
`agent_cap_campaign` over cap, submits one campaign, reads it through `$from`, is refused the
approval tool, and completes synthetic at zero spend; the kill marker starts nothing; and
`_service_main once` hosts a scripted agent with every model-credential check failing the test
if called. Profiles without `provider` still get `provider_not_enabled`. A `$from` naming a
refused submit ends the run `failed script_reference_unresolved` and the next wake runs again;
bad paths are `ProviderError`s while `ScriptExhausted` passes through; whole-arguments
references, deep nesting and profiles or scripts over 256 KiB are refused at load; the
committed `docs/agent-tools/platform-agent-manifest.json` reads whole through
`read_platform_manifest` and builds a registry, and a manifest over 4 MiB is refused.
