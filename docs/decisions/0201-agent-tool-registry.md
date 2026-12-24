# 0201 — One agent tool registry: manifest shape, permission tiers, preview/commit, as_of_cursor and digest pinning

## Status

Accepted. Adds the agent tool registry the open-ended agent loop draws its tools from. Schema 96 (one additive
migration: the store clock and its triggers, and expiring preview rows). No new approval path, no change to
budgets, delegation rules, receipts, the runner or any provider. The loop runtime, run log and kill switches are
separate work; this record defines what they consume. Amended in place after review (before the first
release that carries schema 96): a per-organization cursor clock, untrusted-module limits, single-use previews,
module reads on `.../read`, and the `code` field limited to registry refusals.

## Context

An agent loop that decides its own next step is only as safe as the tools it can call. Every guardrail therefore
has to live at the tool and API boundary, never in the loop's structure. Until now the platform had three partial
catalogs: the control API's routes, the MCP server's scope tables, and a research module's generated manifest of
its own routes (57, now 60, entries with a permission tier, schemas, mutation and idempotency facts and refusal
codes). Nothing tied them together, nothing said which tools a loop may call, and the reasoning runtime pinned only
the MCP tool definitions it offers.

## Decision

1. **One manifest shape.** `src/tessera_control/tool_manifest_schema.json` (JSON Schema 2020-12) and the pydantic
   model in `tool_registry_models.py` describe a document `{manifest_version, module, refusal_shape, permissions,
   tools, $defs}`. An entry has the module builder's fields (`name, method, path, aliases, permission,
   loop_callable, mcp_tool, mcp_scope, mcp_input_schema, input_schema, output_schema, mutates, idempotent,
   idempotency_key_required, refusal_codes, side_effects`) plus, in version 2, `preview_commit`, `as_of_cursor`
   (`none | accepts | accepts_and_echoes`; a boolean is read as the first or last), `cost_class`,
   `data_class_out` (default `private_derived`, fail closed), `subtask_inheritable`, `available` and
   `effect_class` (`none | compute | external_service | physical`, default `none`): what a call can set in motion
   outside the control plane's own records. Every v2 field has a default, so a version 1 document validates
   unchanged. A dump of a loaded entry leaves `effect_class` out when the manifest did not state it, so loading
   the dump again does not turn the default into a statement. The shape is vendored as a schema; no module code is
   imported. Names may contain dots, because the module builder names route-only operations `api.<endpoint>`.
2. **Permission tiers.** `read` changes nothing; `propose` records a proposal or result and never decides;
   `decide_delegated` decides only inside an owner-granted delegation; `owner` is never loop-callable and never
   reachable under an agent scope. Unknown tiers, unknown keys, an owner entry that is loop-callable or has an MCP
   scope, a `physical` entry that is loop-callable, a `read` entry that mutates, a loop-callable mutating entry
   without an idempotency key, and a loop-callable entry named for approval that is not `decide_delegated` are all refused. `loop_callable`
   defaults to false.
3. **The platform's entries are generated.** `build_platform_manifest(app, mcp_server)` walks the served routes
   (`app.openapi()` works in process although the public schema route is off) and the MCP registrations. Each MCP
   tool is declared once in `tool_registry_mcp_table.py` (registration group, scope, the route it reaches, tier);
   `create_server` takes its campaign and retention scope tables from there and refuses to start with an
   undeclared tool, so a new tool cannot appear to an agent without a reviewed declaration. Tool names and scopes
   are unchanged. A route no MCP tool reaches gets an `api.<endpoint>` entry; until the owner-access table
   derived from the authenticated principal lands, its tier fails closed (every non-GET and every owner or
   operator path is `owner`). Idempotency comes from the route's `Idempotency-Key` dependency, schemas from the
   route models. The loop-only tools (`write_note`, `write_memory`, `spawn_subtask`, `ask_owner`, `stop`) and
   the program-document reads are declared here; their handlers are mounted by their owners.
4. **Modules merge; collisions are refused.** `load_module_manifest(path_or_dict, registry)` validates a module
   document and merges it. A duplicate name is refused. An entry is *available* only when its route is served or a
   handler is registered; otherwise it is listed with `available: false` and never offered to a run. A module
   manifest is untrusted input (`tool_registry_loader`), refused with a stable code (`ManifestRefused`): a file
   over 2 MiB (`manifest_too_large`, checked before reading it whole), more than 512 entries
   (`manifest_too_many_tools`), one entry's schemas over 256 KiB (`manifest_entry_too_large`), a missing module id
   (`manifest_module_required`; a loaded manifest never defaults to `platform`), a `platform*` module id
   (`manifest_reserved_module`) or an entry naming another module (`manifest_module_mismatch`), a loop-callable
   entry that is not `decide_delegated` with "approve" in its name, path or an alias (`manifest_approval_path`;
   the entry model applies the same rule to paths), and an entry whose method and path or alias is a platform
   route with a different permission (`manifest_platform_route`; a served route with no platform entry compares
   against the fail-closed route rule). A module cannot relabel an owner route as a loop tool.
   A [scientific agent role](../scientific-agent-roles.md) is stricter about a module tool that a host adds to it.
   The manifest must state `effect_class`, even when it is `none` (`effect_class_undeclared`), and the entry's
   path and aliases must not reach a route of the platform, a core scientific tool or another module, whatever
   permission it declares (`module_route_refused`). A served route is a module's own only when the host says so
   (`ToolRegistry(module_routes=...)`), never because a manifest declares it.
5. **Digests and run toolsets.** `spec_sha256` is canonical JSON of an entry's behaviour fields (prose such as
   `side_effects` is excluded). `effect_class` is part of it only when it is not `none`, and a registry export
   leaves it out in the same case, so entries without an effect keep their digests and export bytes. An export
   therefore does not carry a stated `none`. `catalog_digest(entries)` is sha256 over the sorted `(name, spec_sha256)` pairs,
   in the same canonical JSON the reasoning runtime's tool-catalog pin has always used (that function now calls
   the shared helper; golden digests prove existing pins are unchanged). A `RunToolset` is built from an explicit
   allowlist and is deny-by-default: it refuses unknown names and non-loop-callable entries (`tool_not_allowed`),
   owner entries (`owner_only`) and unavailable entries (`tool_unavailable`); a child can only narrow its parent's
   set to inheritable entries; a pinned digest that differs from the live one is refused
   (`catalog_digest_mismatch`). `decide_delegated` entries are offered only to a run pinned to an owner
   delegation (ADR 0122): the run names it at start, and the toolset carries a `DelegationPin` only when
   `POST /agent-tools/toolset` with `delegation_id` (and the run's `project_id`) verifies it visible to the
   caller, active, unexpired, with readable terms and in the project. Unpinned, the entries are absent and a
   call is refused `tool_not_allowed`. A pin offers, never grants: the server still evaluates the delegation
   and the self-approval rule on every call. A subtask never inherits a `decide_delegated` entry (it needs a
   pinned parent and an inheritable entry, and the manifest never marks one inheritable).
   `POST /agent-tools/toolset` returns a toolset's digest; a reasoning profile may
   carry `tool_registry_digest`, which the runtime checks at start beside the existing MCP catalog pin, halting
   before any model call on a mismatch or refusal.
6. **Preview and commit.** For a mutating loop-callable entry with `preview_commit: true`,
   `POST /projects/{id}/agent-tools/{name}/preview` evaluates the call exactly as a commit would (validation and
   every guardrail) and writes one expiring `agent_tool_previews` row and nothing else. It returns
   `{preview_digest, effect_summary, refusal, as_of_cursor, expires_at}`; a refused preview has no digest. The
   digest binds the tool, the arguments, the evaluated *effect*, the principal, the project and the run, so an
   unrelated change does not stale it but a changed effect does. `.../commit` needs the digest and an
   `Idempotency-Key`; it refuses `preview_required`, `preview_expired` (15 minutes), `preview_mismatch` and
   `preview_stale`, re-runs every guardrail (a refusal that appeared since the preview refuses with its own code),
   then performs the effect through the tool's ordinary path. A commit replayed with the same key returns the
   first result. Reference adapters: `tessera_submit_campaign` (preview = the submit dry-run plus the project's
   remaining monetary limit; commit = the ordinary submit, which grants nothing; a person or the delegated
   approval agent within its caps still approves) and `write_note` (against the note store the loop runtime
   mounts). Other mutating tools are `preview_commit: false` for now. `preview_commit` is per entry: a module
   mounts a preview adapter as the handler of the entries it flags, and the routes refuse the others
   (`invalid_request`). **A preview commits at most once:** the commit binds its idempotency key to the preview
   row before the effect; another key on a used digest is refused `preview_used`, the same key replays the first
   result, a commit whose effect did not happen releases the binding, and re-previewing a used digest returns
   `preview_used` with no digest. The 15-minute `preview_expired` check runs before the binding and stays
   authoritative. A refusal code from the effect path is passed through unchanged; `self_approval` (a proposer
   committing its own version: its principal or its agent-run tree, ADR 0122 point 7) and
   `self_approval_undeterminable` are classified as *escalations* (`escalation: true` on the body,
   `refusal_kind`), not errors. A commit sent with `X-Tessera-Agent-Run-Root` (and a `run_id`) records the
   run tree on what it creates (the submit's `campaign.submitted` event).
   **Transport rule for the loop.** The loop sends a `preview_commit: true` tool only through `.../preview` and
   `.../commit`, and a cursor-capable read (`as_of_cursor` other than `none`) only through `.../read`. The
   ordinary routes and MCP tools those entries also map to stay for people and existing clients; their scope
   checks are the same, so the rule is about evidence (digests and cursors in the run log), not authority. The
   loop runtime enforces and tests it.
7. **as_of_cursor.** SQLite keeps no history, so a cursor cannot rebuild old state. Triggers on every table the
   campaign-status and result-summary reads depend on advance the owning organization's monotonic clock
   (`agent_state_clocks`) and stamp the changed resource in that organization (`campaign:<id>`,
   `research:<project_id>`, `events`); a child row reaches its project or campaign through its parents. One
   tenant's writes therefore never move, reveal or invalidate another tenant's cursor. A row whose organization
   or key cannot be derived (a child deleted after its parent) stamps `campaign:*` or `research:*` in every
   organization: fail closed, never a missed change. The campaign-status read also joins a Salad stage's study
   source, so it depends on its project's `research:<project_id>` key as well as its own `campaign:<id>` key.
   `POST /projects/{id}/agent-tools/{name}/read` answers at
   the caller's organization head and echoes it; given a cursor it answers only if the cursor is not ahead of
   that head and none of the read's resources changed after it, and otherwise refuses `cursor_unavailable`,
   never silently fresher data. A malformed or future cursor, a change during the
   read, or a missing trigger (a later migration that rebuilds a table drops them) also refuses. Access is
   re-checked live on every read; the cursor pins content only. A test records every table those reads touch and
   fails if one is not covered. A module read mounted as a registry handler is served by `.../read` with the
   authenticated principal: one declared `as_of_cursor: none` is admitted with a `cursor_unsupported` warning (a
   requested cursor is not applied and the answer says so; `RunToolset.warnings` and the toolset route list the
   same warning so the run log records it), and a cursor the module echoes only in the `X-Tessera-Cursor`
   response header counts the same as a body echo (the body is passed on unchanged; an echo that differs from the
   requested cursor, or two different echoes, refuse `cursor_unavailable`). Every `.../read`, `.../preview` and
   `.../commit` answer carries the entry's `data_class_out` (for example `private` for a cut export), and
   `ToolResult` gained `warnings` and `data_class_out` with defaults, so the loop and run log can enforce data
   rules.
8. **Refusal body.** Refusals from the registry routes are `{detail, code}`. Underlying store refusals relayed by
   those routes keep their status and `detail` and gain a stable code (`forbidden`, `not_found`, `conflict`,
   `invalid`, ...). Only registry refusals (`ToolRefused`, `ToolForbidden`) and refusals relayed by these routes
   carry the marker that adds `code`; an ordinary route's error body stays `{detail}` even when the error has a
   code attribute. Amendment (v0.151.1): a further exception is the `coded_refusal` marker, which campaign submit,
   approval and the other admission routes running the same sealed-input check set only for the documented
   holdout and plan-seal codes of [Trading module v1](../trading-module-v1.md); that body is `{detail, code}` and
   never an escalation. The platform-reserved codes are listed in `GENERIC_REFUSAL_CODES`; a module must not reuse
   one with another meaning.

## Consequences

- The registry decides what may be *offered*; the control API still authenticates and re-checks every call. A
  loop principal holding an owner tool is impossible by construction, and approval stays where it was.
- A run not pinned to a verified delegation never sees a `decide_delegated` tool; a pinned run sees it but
  still cannot approve its own campaign or its run tree's (`self_approval`). A pin is checked at run start;
  a delegation revoked or expired later is refused by the server per call, not removed from a resumed
  run's toolset.
- Project-wide research keys make `cursor_unavailable` more likely under activity in the same project; that is
  the honest answer until finer keys are needed. The program-document reads are declared `as_of_cursor: none`
  until they have both a reader branch and clock triggers; until then a loop gets them with a
  `cursor_unsupported` warning.
- Every write to a tracked table (about 54, including bulk gate-row inserts) also updates one clock row and one
  version row, after a few indexed lookups to find the row's project and organization.
- A module whose own routes are mounted into the control API is walked as platform routes too, so its non-GET
  routes are `owner` there and its module entries for them are refused until the owner-access table decides
  route permissions.
- A new MCP tool needs a declaration, and a change to the agent view of the manifest needs the committed
  `docs/agent-tools/platform-agent-manifest.json` regenerated (`tessera mcp manifest --agent-view --out ...`).
- The commit re-checks the project budget outside the submit transaction; the submit itself and approval keep
  their own checks, so the window can only admit a proposal, never spend.
