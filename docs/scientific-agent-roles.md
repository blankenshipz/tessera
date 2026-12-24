# Scientific tools and agent roles

Tessera declares four families of scientific tools and five agent roles that use them. Both build on
the [agent tool registry](decisions/0201-agent-tool-registry.md): a role is a pinned toolset, not a
new runtime.

These tools are neutral: none is specific to a field of science. A domain package declares its own
tools in its own module manifest, and a host may [add them to a role](#add-a-domain-modules-tools).

**What exists today:** the tool contracts, the shared checks on calls and answers, the role profiles
and the separation checks, as Python library code. **What does not:** no route, MCP tool or command
for these tools is mounted, no scientific handler ships with the platform, and no default agent uses
a role. The default platform catalog does not list the tools and its digest is unchanged. An
operator's package opts in and supplies the handlers. Until a handler calls the checks described
here, they protect nothing.

## Tool families

### Generative design (`generative_design`)

| Tool | Route | Permission | Effect | Purpose |
| --- | --- | --- | --- | --- |
| `tessera_objective_front` | `GET /projects/{project_id}/objective-fronts/{score_id}` | `read` | `none` | Read a feasible front with its candidate counts and calibration warnings. |

### Simulation and verification (`simulation_verification`)

| Tool | Route | Permission | Effect | Purpose |
| --- | --- | --- | --- | --- |
| `tessera_cascade_status` | `GET /cascades/{cascade_id}` | `read` | `none` | Read a cascade's stages, promotions, refusals and infrastructure failures. |
| `tessera_service_lease_status` | `GET /service-leases/{lease_id}` | `read` | `none` | Read a service lease's state, expiry and spend. |

### Analysis and diagnostics (`analysis_diagnostics`)

| Tool | Route | Permission | Effect | Purpose |
| --- | --- | --- | --- | --- |
| `tessera_oracle_drift_report` | `GET /oracle-calibrations/{oracle_id}/drift` | `read` | `none` | Read bias, spread and interval coverage by validity domain. |
| `tessera_experience_batch_preview` | `GET /experience-batches/{batch_id}/preview` | `read` | `none` | Read which records would enter retraining, and why. |
| `tessera_split_leakage_report` | `GET /data-splits/{split_id}/leakage-report` | `read` | `none` | Read group overlap and near-duplicate findings, without sealed members. |

### Physical oracles (`physical_oracle`)

| Tool | Route | Permission | Effect | Purpose |
| --- | --- | --- | --- | --- |
| `tessera_oracle_request_draft` | `POST /external-oracles/requests/drafts` | `propose` | `none` | Draft a physical trial for the owner to decide. Nothing is sent. |
| `tessera_oracle_request_status` | `GET /external-oracles/requests/{request_id}` | `read` | `none` | Read a request's state, items, deadline and settlement digest. |
| `tessera_oracle_request_release` | `POST /external-oracles/requests/{request_id}/release` | `owner` | `physical` | Release the exact request digest the owner was shown. |
| `tessera_oracle_request_cancel` | `POST /external-oracles/requests/{request_id}/cancel` | `owner` | `physical` | Ask the oracle to cancel; completion depends on the oracle. |
| `tessera_oracle_receipt_append` | `POST /external-oracles/requests/{request_id}/receipts` | `owner` | `none` | Append a receipt signed by the registered oracle signer. |

The three `owner` tools have no agent scope, and no run can hold them. Only release and cancel have a
`physical` effect. Appending a receipt adds signed evidence to the request's record and moves nothing
in the world. Posting receipts is restricted to the owner or a registered signer; which of the two,
and with what credential, is not settled yet, so the contract declares the stricter `owner`.

**The request is the wait.** No campaign or stage stays open for a physical oracle. The campaign that
drafts a request ends, and its receipt names the request. The request has its own states (`draft`,
`released`, `accepted`, `running`, `settled`, `cancel_requested`, `cancelled`, `rejected` and
`unknown`) and holds no worker, grant, lease or campaign slot. Settlement produces a
content-addressed artifact, reported as `settlement_digest` only when the state is `settled`. A later
campaign pins that artifact as an ordinary input. This is the contract a handler must keep; the
platform does not implement oracle requests yet.

## The shared contract

- **Three surfaces, one contract.** Each tool's route, MCP name and scope, and command verb come from
  one adapter in `tessera_control.scientific_tools`. The REST route is the source of truth.
- **Effect class.** `effect_class` says what a call can set in motion outside the control plane:
  `none`, `compute`, `external_service` or `physical`. A `physical` entry can never be loop-callable.
  The default, `none`, is left out of an entry's digest, so existing pins still match.
- **Preview, then commit.** Every mutating tool that a run can call has a dry run. It returns a digest
  over the tool's contract, the arguments and the price. A commit must send that digest back:
  without one it is refused with `preview_required`, and with another with `preview_mismatch`.
- **Idempotency.** Every commit needs an idempotency key (`idempotency_key_required`). The handler
  must return the first result for a repeated key and never start a second job.
- **Budgets.** Costs come only from the server's rate card. A payload states the most it accepts and
  cannot state a price. Without a price, a preview warns and a commit is refused with
  `rate_card_missing`. A call above the server's cap or its own ceiling is refused with
  `budget_exceeded`.
- **Bounded answers.** An answer is at most 64 KiB and lists have fixed limits. A larger answer is
  refused with `response_too_large`, not cut short.
- **Pages.** The objective front, experience preview, drift report and leakage report are paged. The
  handler returns fewer rows and a `next_cursor`; the caller sends that value back as `cursor` with
  the same arguments. `next_cursor` is null on the last page. The other answers have no pages, so
  their handler must keep them within the limit.
- **Untrusted text.** Each answer names the fields that hold free text, which comes from labs, files,
  models or agents. It is attributed data, never instructions. Every other field has a fixed format:
  a number, a flag, a digest, an identifier, a unit without spaces such as `eV/atom`, a listed value
  or an RFC 3339 time with an offset. A fixed format does not make a value true.
- **Sealed data.** Calls that refer to sealed data are refused with `data_class_refused`, or
  `sealed_descendant_refused` for an experience batch. A leakage report says that sealed members
  exist, never which or how many.

Some answers have rules of their own:

- A cascade stage reports `finished` and `converged` separately. If the scheduler cannot be reached,
  its state is `unknown` and neither is claimed.
- An objective front always carries its candidate counts and calibration warnings.
- An oracle draft needs every justification field: `decision_changed_by`, `uncertainty_before`,
  `expected_after`, `cheaper_alternatives`, `max_cost_cents`, `physical_units` and `failure_plan`. The
  whole justification is at most 48 KiB as UTF-8 JSON, because the answer repeats it. A larger one is
  refused with `invalid_request`.
- A request's status, and a receipt, list each item once: as settled or as missing, never both.
- A drift report on samples that were not a random audit is served, not refused, and must carry a
  `bias_label`.

## Opt in

Register the families you serve on your own registry, with a handler for each tool:

```python
from tessera_control.scientific_tools import register_scientific_tools

register_scientific_tools(
    registry,
    families=["analysis_diagnostics"],
    handlers={"tessera_split_leakage_report": read_leakage_report},
)
```

A tool with neither a handler nor a served route is listed as unavailable and never offered to a run.
A tool with a preview phase needs a `PreviewAdapter` from `tessera_control.agent_tool_preview` as its
handler. A handler calls `validate_scientific_tool_call` before any effect, passing the server's rate
card, cap and sealed references, and `check_scientific_tool_output` on its answer.

## Roles

| Role | Does | Never does |
| --- | --- | --- |
| Designer | Proposes candidates and plans | Approve, or see sealed results |
| Simulation operator | Follows approved cascades, handles infrastructure failures | Change promotion rules |
| Analyst | Interprets results, drafts reports | Edit measurements, or see sealed members |
| Critic | Looks for leakage, exploited evaluators and weak controls | Change anything, or share a principal or run tree with the designer it reviews |
| Physical-trial planner | Drafts oracle requests | Release, cancel, sign or repeat a trial |

| Tool | Designer | Simulation operator | Analyst | Critic | Physical-trial planner |
| --- | --- | --- | --- | --- | --- |
| `tessera_cascade_status` | no | yes | yes | yes | yes |
| `tessera_experience_batch_preview` | no | no | yes | yes | no |
| `tessera_objective_front` | yes | no | yes | yes | yes |
| `tessera_oracle_drift_report` | no | no | yes | yes | yes |
| `tessera_oracle_receipt_append` | no | no | no | no | no |
| `tessera_oracle_request_cancel` | no | no | no | no | no |
| `tessera_oracle_request_draft` | no | no | no | no | yes |
| `tessera_oracle_request_release` | no | no | no | no | no |
| `tessera_oracle_request_status` | no | no | no | no | yes |
| `tessera_service_lease_status` | no | yes | no | no | no |
| `tessera_split_leakage_report` | no | no | yes | yes | no |

A host may also name these platform and loop tools for a role. They are not in the default toolset.

| Role | Platform and loop tools |
| --- | --- |
| Designer | `ask_owner`, `read_agent_budget`, `read_memory`, `stop`, `tessera_list_program_documents`, `tessera_read_program_document`, `tessera_validate_campaign_spec`, `write_note` |
| Simulation operator | `ask_owner`, `read_agent_budget`, `read_memory`, `stop`, `tessera_campaign_logs`, `tessera_campaign_stage_status`, `tessera_get_campaign`, `tessera_rerun_campaign`, `write_note` |
| Analyst | `ask_owner`, `read_agent_budget`, `read_memory`, `stop`, `tessera_campaign_comparison`, `tessera_campaign_results`, `tessera_experiment_results`, `write_note` |
| Critic | `ask_owner`, `read_agent_budget`, `read_memory`, `stop`, `tessera_campaign_comparison`, `tessera_campaign_results`, `tessera_experiment_results`, `tessera_program_results` |
| Physical trial planner | `ask_owner`, `read_agent_budget`, `read_memory`, `stop`, `write_note` |

There is no separate tool for a plan or a report: a designer or analyst drafts one as a note.
No core tool submits work to a cascade; a domain module's tool may.

### Build a toolset

```python
from tessera_control.scientific_agent_roles import RoleRunContext, build_role_toolset

designer = build_role_toolset(registry, "designer")
critic = build_role_toolset(
    registry,
    "critic",
    run=RoleRunContext(critic_principal, critic_run, critic_root),
    reviews=RoleRunContext(designer_principal, designer_run, designer_root),
)
```

The result is an ordinary `RunToolset`. Record its `catalog_digest` and pass it back as
`pinned_digest` when the run resumes; a changed catalog is refused with `catalog_digest_mismatch`.
Pass `parent_toolset` for a subtask, which can only narrow what its parent holds. Pass `tools` to
choose some of the profile, or to add its platform tools. A tool that cannot be offered refuses the
whole build, so nothing is dropped silently. `tools` and `module_tools` are collections of names; a
bare string is refused with `tool_names_invalid`.

A name in the profile is not enough. A platform or loop tool must be registered by the platform, and a
scientific tool by the core scientific module; otherwise it is refused with `tool_origin_refused`. A
scientific tool must also match the contract declared in `tessera_control.scientific_tools`, or it is
refused with `tool_contract_mismatch`. This matters in a registry that does not serve a family, where
another module could register the family's names.

`check_role_action` answers for one call: is this action in the role, and do the separation rules
hold now? It does not check arguments, budget or approval. Pass the run's `toolset`: without it, only
the name of a platform tool is checked, not the entry behind it.

### Add a domain module's tools

A domain package registers its tools through its own module manifest. No role receives them by
default. The host names each one in `module_tools`:

```python
operator = build_role_toolset(
    registry,
    "simulation_operator",
    module_tools=["tessera_example_submit"],
)
```

Each tool's manifest entry must state its `effect_class`, even when it is `none`. The manifest's
default is `none`, so an entry that leaves the field out might only have forgotten it; a role refuses
it with `effect_class_undeclared`. This applies to version 1 and version 2 manifests, and the platform
accepts the field in both. A tool that declares nothing can still be registered; it just cannot join a
role this way. Dumping a loaded manifest leaves an undeclared field out, so a dump that is loaded again
is still undeclared. Only copying the field's value by hand turns the default into a statement.

A registry export leaves out `effect_class` when it is `none`, so that existing exports keep their
bytes. An export therefore does not carry the statement: a module manifest made from one must declare
`none` again before a role accepts its tools. Exported effects other than `none` are kept. Load the
module's own manifest rather than an export where you can. Core and platform tools are not affected.

Each tool's live registry entry must pass the checks that the profile's own tools pass: no physical
effect, no owner tool, no delegated decision and no sealed or mixed answer. The critic adds only
reads that set nothing in motion. The tool must also come from a module other than the platform and
the core scientific module, and cannot reuse a name that the roles already define. Everything else is
refused with `tool_not_allowed`.

The tool's route must be its own too, because a call goes to the entry's path, not to its name. The
path and every alias are compared with the served routes, with the registered platform, core and other
modules' entries, and with the route of every core scientific tool, registered or not. If a call could
reach one of those, the tool is refused with `module_route_refused`, whatever the manifest says about
permission, effect or data. So this is not a way to add a platform route outside the profile.

- A parameter matches any segment: `/samples/latest` and `/samples/{id}` are the same route here.
  The case of literal segments and trailing slashes are ignored. A module's own parameter also matches
  several segments, because an argument can hold an encoded slash. The one exception is a segment that
  is exactly `{project_id}`, which the platform fills. That name is case-sensitive: `{PROJECT_ID}` is
  an ordinary parameter that the caller fills. Give a module's routes a prefix of their own.
- A path must be plain: it starts with `/` and has no query, percent-encoding, empty segment or dot
  segment.
- Two entries of one module on the same method and path are both checked, so a second name does not
  hide that the first is sealed or physical.

A served route counts as the platform's unless the host says which module owns it. A manifest cannot
say so. A module whose tools have handlers and no served route needs nothing. For one that serves its
own routes, name them when you build the registry:

```python
registry = ToolRegistry(
    platform_routes,
    module_routes={"example.domain": [("GET", "/example-samples/{sample_id}")]},
)
```

`platform_registry` takes the same argument for routes mounted in the control API. The platform also
lists a mounted route under an `api.` name. That listing is accepted for a route the host gave to the
module, if both declare the same permission. A mounted route other than `GET` is listed as `owner`, so
a module tool on it is refused.

The check knows only the routes that the registry was given. Build roles on a registry that has all of
the control plane's served routes; a partial copy cannot reveal a clash with a route it leaves out.

Added tools are part of the pinned digest: pass the same `module_tools` when the run resumes. A
subtask holds one only if its parent does and the host names it again. `check_role_action` accepts one
only with the `toolset` that holds it. It checks the entry again and compares its route with the core
scientific tools, but it has no registry, so only `build_role_toolset` checks who owns the route.

A module's handler does its own argument, budget and approval checks. `validate_scientific_tool_call`
and `check_scientific_tool_output` cover the core tools only.

## Separation of duties

These rules compare identities the server recorded, never ones a payload claims. Anything missing or
malformed is refused. Text and raw bytes are never a record, even when empty.

- **No role approves.** Owner tools, delegated approvals, physical effects and sealed answers are
  refused from the live registry entry, even under a name the role is allowed.
- **A critic is separate.** `check_critic_separation` needs a different principal and no run in common:
  not the same run, not the same root, and no ancestor or descendant. A critic's toolset cannot be
  built without it.
- **A proposer never signs.** `check_receipt_signer_allowed` refuses the trial's proposer and every run
  in its tree. A signer that is not an agent is marked `outside_agent_run` by the server; missing run
  ids never imply that. `registered_signers`, the server's record of the oracle's signers, is
  required: a missing or unreadable record is refused, so a failed lookup never passes. The function
  never verifies the signature. The receipt route must do that.
- **A trial is not repeated.** `check_trial_not_repeated` compares the protocol and item with the
  server's record of earlier requests. Rewording the justification or naming another oracle does not
  make a trial new.

A run tree is only as complete as the record passed in. Give the true root of each run: the root is
what connects runs that do not list each other.

## Refusal codes

These are the codes that the roles and the shared checks return, and those a tool's contract declares
for its handler.

| Code | When |
| --- | --- |
| `role_unknown` | No role has that name |
| `role_action_refused` | The action is one that no role takes, such as approving or signing |
| `role_cannot_approve` | The tool is a delegated decision |
| `role_read_only` | The critic asked for a tool that changes something or sets work in motion |
| `owner_only` | The tool is an owner tool |
| `physical_effect_refused` | The tool has a physical effect |
| `data_class_refused` | The tool can answer with sealed data, or the call refers to it |
| `sealed_descendant_refused` | An experience batch is sealed or derived from sealed data |
| `tool_not_allowed` | The tool is not in the role, the parent or the registry, or is not a domain module's tool |
| `tool_unavailable` | The tool has no mounted handler |
| `tool_names_invalid` | `tools` or `module_tools` is not a collection of strings |
| `tool_origin_refused` | A module registered a name that belongs to the platform or the core scientific module |
| `tool_contract_mismatch` | A scientific tool differs from its declared contract |
| `effect_class_undeclared` | A domain module's manifest does not state the tool's effect |
| `module_route_refused` | A domain module's tool declares a route that is not plain, or that the platform, a core scientific tool or another module owns |
| `catalog_digest_mismatch` | The live catalog differs from the pinned one |
| `critic_separation_undeterminable` | The critic's or designer's identity is not fully known |
| `critic_is_designer` | Both have the same principal |
| `critic_in_designer_run_tree` | They share a run or a root |
| `signer_identity_undeterminable` | The signer's or proposer's identity is not fully known |
| `signer_is_proposer` | The proposer tried to sign |
| `signer_in_proposer_run_tree` | A run in the proposer's tree tried to sign |
| `signer_not_registered` | The signer is not registered for the oracle |
| `signer_registry_undeterminable` | The record of registered signers is missing or unreadable |
| `trial_history_undeterminable` | The record of earlier trials is missing or unreadable |
| `trial_repeated` | An item was already requested under the same protocol |
| `invalid_request` | The arguments are not valid, such as an incomplete oracle draft |
| `oracle_justification_missing` | An oracle draft lacks a justification field |
| `idempotency_key_required` | A commit has no valid idempotency key |
| `preview_required` | A commit has no preview digest |
| `preview_mismatch` | The call or its price differs from the preview |
| `budget_exceeded` | The items, ceiling or price are above the limit |
| `rate_card_missing` | The server's rate card does not price the call |
| `output_invalid` | A handler's answer does not match the tool's contract |
| `response_too_large` | A handler's answer is above the size limit |
| `forbidden` | The handler refuses the caller |
| `not_found` | The handler finds nothing at that route |
| `cascade_not_found` | The handler finds no such cascade |
| `lease_not_found` | The handler finds no such service lease |
| `item_changed` | The request digest is not the one the owner was shown |
