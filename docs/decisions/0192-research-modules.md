# 0192 — Research modules on a domain-neutral Research base

## Status

An amendment is proposed and awaits the owner's decision:
[ADR NNNN](adr-NNNN-secondary-research-modules-materials-robotics-worldsim.md). It would permit
materials science and world simulation as secondary modules, and describes neutral plugin groups
through which any module can add routes, MCP tools and commands. Until the decision is recorded,
this ADR stands as written.

Proposed for the module system as a whole. Slices implemented so far: the
loader and optional module pin; registered metric categories; optional
`available_at` on dataset snapshot declarations with an as-of admission check;
a purged walk-forward split kind; a Trading module skeleton shipped as its own
distribution (manifest, namespaced metric categories, a split policy, and the
plan experiment format with an EXAMPLE experiment); and instance enable/configure
(schema 99, proposals, owner or delegated approval, control API, propose-only
MCP tools, and a desktop Modules page). Every hook is optional: omitting it
reproduces the behaviour from before this ADR, and existing specs, receipts, manifests
and published JSON Schemas verify identically. One later exception: a module
that owns a locked plan must provide `plan_sealed_inputs` (it returns `[]` to pin
nothing), or plan seals refuse with `plan_seal_unreadable` (ADR 0068 section 8). The Trading package does not
fetch, purchase, or vendor-connect, and it does not wire licence or Salad
policy changes.

**Wire names.** The wire keeps `module_id`, `module_digest` and
`config_digest` (and a dotted `ModuleId` up to 200 characters). An earlier
proposal kept `pack_id`/`pack_digest` with `module_id` as an alias; the
instance owner chose `module_id` (2026-11-25), so there is no `pack_*`
alias. Only the entry-point group keeps the `tessera.research_packs`
compatibility alias.

Builds on [ADR 0038](0038-campaign-specs-and-platform-campaign-runner.md) (specs,
approvals, receipts), [ADR 0040](0040-multi-stage-multi-vendor-campaigns.md) (v2
specs), [ADR 0042](0042-standing-approvals-and-scheduled-campaign-starts.md) (approval binds a spec digest),
and [ADR 0164](0164-sealed-role-inputs.md) (optional v2 fields omitted from the
canonical form when absent). Complements [ADR 0036](0036-generic-salad-gpu-workloads.md)
and ADR 0038's rule that program-specific drivers live outside this repository.

Schema 99 (renumbered at merge from 94) adds `research_module_state`, `research_module_proposals` and the
append-only `research_module_delegated_decisions` ledger, with triggers that
keep decided proposals, state rows and ledger rows. The migration is
registered with `claim_schema_version`, which fails loudly if another change
already claimed the version. If another change owns 94 when branches merge,
renumber (`RESEARCH_MODULES_SCHEMA_VERSION`, `LATEST_SCHEMA_VERSION`, the
fresh-database INSERT in `store.py`, and a recomputed fingerprint). Installing or omitting a module must
not change existing specs, approvals, receipts or `MetricCategory` literals.
With no modules enabled (the default empty table), nothing registers, so
existing instances stay unchanged.

## Context

Tessera's safety plumbing (grants, custody, licence and data-class guards,
approvals, sealed holdouts, receipts) is already domain-neutral. Domain
vocabulary grew up in place: `MetricCategory` in
`src/tessera_control/evaluation_models.py` is a closed list that includes
chemistry-flavored names (`scaffold_ood`, `ingredient_holdout`, `family_holdout`),
and Trading work needs time-ordered splits, as-of availability and its own
metrics.

Chemistry is not a Tessera module. Running chemistry and PDF experiments stay
experiment content under the gitignored `experiments/` workspace (ADR 0036,
ADR 0038). The base module is Research. Trading and Robotics are secondary
modules on top of it. A second shared Action module (orders, actuator commands,
kill switch, promotion ladder) is out of scope here.

## Decision

1. **Research modules.** A module is an installable Python object that exposes
   `manifest()` returning a `ResearchModuleManifest` (`module_id`,
   `module_version`, `contract_version`, `display_name`, and optional
   `interfaces`, `domain`, `required_checks` and `metric_vocabulary`). The
   registry fills `config_schema` (the JSON Schema of `config_model()`) and
   `content_pins` (sha256 of every file in the module's package, the experiment
   included); a declared value must match. The canonical digest of that
   effective manifest is the module digest, so a change to code, config
   schema or experiment changes it. Vocabulary is declared data: a module owns the
   category namespace named by the last segment of its id
   (`tessera.trading` owns `trading.*`), and a second module may not claim the
   same namespace. An optional `register()` hook runs after the declared
   vocabulary is registered; if it raises, adds undeclared categories, or
   changes the provider, gate-class, program-budget or trust registries, every
   category added since the call began is removed and the module is refused.
   Modules cannot replace a registered module, widen trust, write approvals or
   gates, replace a built-in provider, or raise caps; the enforcement test
   suite runs over every installed module. A module that declares the
   `SplitPolicy` interface must expose `split_policy()` naming a
   Research-base split kind.

2. **Loader.** `tessera_control.research_modules` follows
   `campaign_providers.load_plugin`: entry points first, else a dotted module
   path; a failed load leaves nothing half-registered; a second object with the
   same `module_id` is refused. Entry-point groups are
   `tessera.research_modules` and the compatibility alias
   `tessera.research_packs`. Discovery imports each entry point once (cached),
   and a broken entry point is listed with its error without hiding the
   others. `configure_modules()` is called from the control CLI next to
   `configure_providers`; it registers only modules with an approved enabled
   row whose digest and config still match, and audits every row it skips
   (`research_module.activation_skipped`). Installing a package never enables
   a module.

3. **Optional pin on the v2 spec.** `CampaignSpecV2` may carry `module_id` and
   `module_digest` together, and may also pin `config_digest`. All three are
   omitted from the canonical dump when absent, so every existing spec digest
   is unchanged. `config_digest` requires the module pin. A v1 spec does not
   take the fields. The pin is part of the spec digest when present, and
   `normalize` carries it. Stored specs (parsed with `providers=False`) remain
   readable if the module is not loaded. Every admission path (submit,
   forward approve, delegated approve, standing start, steering and cleared
   submissions, through `_check_references`) checks the live registry, and the
   runner re-checks while the campaign runs, failing it with the code as its
   stop reason. Missing module is `module_unavailable`, a digest that does not
   match is `module_digest_mismatch`, a config digest that does not match is
   `module_config_digest_mismatch`, and a spec that pins a module with a
   non-empty config but no `config_digest` is `module_config_digest_required`.
   These are 409 conflicts at the API; the delegated path and a standing
   start keep the code as the refusal reason. Amendment: campaign submission and
   approval refuse a pin of an installed module that is not enabled on the server
   with `module_disabled_on_server` instead of `module_unavailable`; the stop
   reasons of a running campaign and of a standing start do not change.

4. **Receipts.** `build_receipt` includes `module_id` and `module_digest` next
   to `spec_digest` only when the stored spec has the pin, and includes
   `config_digest` only when that pin is present as well. Other receipts keep
   their shape and digest.

5. **Registered metric categories.** Every existing
   `MetricCategory` literal stays valid forever and is never renamed. Modules
   may register additional *namespaced* categories (a dot is required, for
   example `trading.rank_ic`). New records (gates, plans, specs at submit) must
   use a core or registered name. Stored records (program reviews, stored
   specs, MCP local validation) are re-read structurally: any core or
   syntactically namespaced name is accepted, so disabling a module or a
   restart never makes them unreadable. `CoreMetricCategory` keeps the
   original `Literal` for introspection, and the published JSON Schema stays
   the core enum. Display labels exist for the chemistry-flavored core names
   and for registered categories (returned by `GET /modules`); the wire values
   do not change.

6. **Optional `available_at` and `as_of`.** A dataset snapshot declaration
   may carry an optional UTC `available_at`, omitted when absent so existing
   declarations stay unchanged. A v2 spec may carry an optional `as_of`
   (omitted when absent). Admission refuses a dataset snapshot input whose
   `available_at` is later than `as_of` (`input_not_yet_available`). A pinned
   module whose `required_checks` include `lookahead_reidentification`
   (Trading) also requires `as_of` (`as_of_required`) and a declared
   `available_at` on every snapshot input (`available_at_required`). The
   ingestion record (`RegisterDatasetSnapshot`) does not take `available_at`:
   it has no column to keep it. Availability is snapshot-level, one instant per
   snapshot; point-in-time data is cut into one snapshot per walk-forward fold.
   Row- or feature-level availability is not expressed.

6a. **Required checks fail closed (adversarial review 2, H-3; maintainer, D-2).**
   Check ids are core vocabulary (`research_checks.KNOWN_CHECKS`:
   `lookahead_reidentification`, `purged_walk_forward`,
   `beat_baseline_and_null`, `kill_rule`). A manifest naming any other id is
   not registered. Admission (submit, approve, delegated approve, standing
   start) refuses a pinned spec unless every required check of the module has
   a verifier on the instance and it passes: `required_check_unknown`,
   `required_check_unverifiable` or `required_check_failed` (409, reason code
   on the delegated path). `lookahead_reidentification` is verified by the
   as-of check above. The other three have no verifier yet, so
   every Trading-pinned campaign is refused until the plan-binding and
   split-lock verifiers land. That is deliberate: a check is never skipped.
   `GET /modules` shows each check as `verifiable` or `unverifiable`.

6b. **Per-stage availability bounds and the `as_of` ceiling (gate path v2).**
   Each input of a stage has a cap; its `available_at` (snapshot declaration
   or dated rows; an `artifact` input's source `as_of`) must not be after the
   cap, and never after `as_of`. A stage with a single `purged_walk_forward`
   lock caps its inputs at the fold's training end
   (`as_of_after_fold_train_end`), except the inputs it names in
   `gate_evidence.test_inputs`, which are capped at that fold's test end, read
   from the stored lock rows, unverified here; the `purged_walk_forward` check
   verifies the lock (`as_of_after_fold_test_end`). A
   stage feeding a fold stage through stage inputs is capped at the earliest
   training end of the folds it feeds. A stage bound to a lock set
   (`split_lock_ids`) caps its non-stage inputs at the latest test end of its
   locks. A stage that declares `test_inputs` may not feed, through any chain
   of stage inputs, another single-lock stage (`test_input_feeds_fold`). In a
   strict campaign whose module declares a split policy, `as_of` must not be
   after the first day of the plan's sealed window
   (`as_of_after_sealed_window_start`), and a stage with no lock may hold no
   input available after the plan's first test day
   (`input_after_plan_test_start`); a strict module with no split policy keeps
   the first-test-day ceiling on `as_of` (`as_of_after_plan_test_start`). A
   policy without a readable sealed window is `plan_unresolvable`. There is
   no date exemption for the sealed holdout snapshot: it is governed by the
   plan seal, by digest. All of these are 409 refusals; `test_inputs` shape
   errors are refused at parse. The full bounds table and what is only
   declared are in `docs/trading-module-v1.md`, "Walk-forward input bounds".

7. **Purged walk-forward split kind.** The Research base offers a purged
   walk-forward with an embargo, respecting `MAX_SPLIT_MEMBERS`. Keys are
   sessions: ISO days or ISO UTC timestamps (episodes), one kind per calendar,
   never `(day, entity)`. The partitions it returns lock `train` and `test`,
   the `embargo` and `purged` sessions when non-empty, and a `policy`
   partition recording the parameters, so the membership digest proves how
   the fold was built; `verify_policy_partitions` rebuilds and checks it.
   Trading supplies the day keys and parameters (`split_policy()`). This is a
   new split kind alongside existing holdout locks; it does not change
   `campaign_holdout`, `CreateSplitLock`, or
   `GateSplitStore.create_split_lock`.

8. **Trading skeleton.** `tessera_trading` is a separate distribution
   (`packages/tessera-trading`, `tessera-trading`) with its own entry point;
   a default `tessera-control` install neither ships nor lists it. It ships a
   manifest (domain, required checks, metric vocabulary), a split policy, the
   plan experiment format (a JSON Schema) and a clearly labelled
   EXAMPLE experiment with placeholder values. An instance's real experiment is private to
   the instance and is never part of the package or published as a digest:
   the module config names a locked plan experiment (`experiment_ref`,
   ADR 0194) whose `trading` extension is the experiment. There is no file
   setting and no EXAMPLE fallback (maintainer, D-4): enable and configure refuse a
   config whose ref is not the experiment's current locked version
   (`module_config_refused`), and so does every activation, so locking an
   amendment that supersedes the referenced plan deactivates the module at
   once (the lock response lists the modules it re-checked). A module may
   expose `validate_instance_config(config, resolve=...)` for checks a schema
   cannot make; the registry runs it on propose, approve and activation.
   A hook may raise `InstanceConfigRefused(code, detail)` (a `ValueError` in
   `research_modules`): core then reports `config_refused:<code>` (also the
   `activation_problem`) and appends the detail, cut to its first line and
   200 characters, to the 409 `module_config_refused` message. A code that
   does not match `^[a-z][a-z0-9_]{0,63}$`, and any other exception, give the
   bare `config_refused`, because arbitrary exception text could echo config
   values, which may hold secret references.
   Registration reads the split kind from `split_policy_kind()`, never from a
   default plan. Locking the
   experiment is the instance owner's decision. It does not fetch, purchase, or vendor-connect. It is not enabled
   until an approved enable proposal exists for the instance.

9. **Instance enable, config, and governance.** The manifest may declare a
   pydantic config schema with defaults. Any field whose name looks like a
   secret (`secret`, `token`, `password`, `api_key`, `credential`, ...), at
   any depth, must be an `OpaqueSecretRef`; a config model that would store a
   raw secret is refused. Validated config has a canonical digest and is
   re-validated when the proposal is applied and at activation. Module state
   is instance-wide, so:

   * Reads and proposals are limited to the instance organization. A
     proposal always pins the state revision it was made against; a stale
     proposal cannot apply. `enable` refuses an enabled module, and a
     re-enable keeps the stored config (changing config is `configure`).
     `disable` also works for a module that is no longer installed.
   * A direct approve or reject is the **instance root owner's**: a
     `human_session` issued under the root `local_owner` credential, or that
     credential itself labelled `desktop-owner` (recorded as
     `owner_automation_unverified`) or `tessera-cli:<label>` (the headless owner
     CLI; recorded as `owner_automation_labelled`). Other automation labels, enrolled
     people, agents and other organizations are refused. The owner may
     approve a proposal they made; nobody else decides directly.
   * A **delegated decision** mirrors the campaign delegated-approval path
     (ADR 0122) and is how an agent may decide: the enrolled caller needs the
     dedicated `modules:decide_delegated` scope (not
     `campaign:decide_delegated`), and the delegation must be active, of the
     instance organization, created by the still-live instance owner with an
     unchanged credential, carry a `module_rule` covering the action and
     module, and have `max_approvals` left (module approvals and campaign
     approvals share the count). A caller may never decide a proposal it made
     (`self_approval`, by principal or credential). An optional `module_rule`
     on `DelegationTerms` is omitted when absent so existing terms digests
     stay unchanged; without it, a delegated decision fails closed
     (`no_module_rule`).
   * Every delegated outcome is a row in the append-only
     `research_module_delegated_decisions` ledger. A refusal rolls the
     command back, so its `escalated` ledger row and the
     `research_module.delegation_escalated` audit event are written in their
     own transaction afterwards, as the campaign path does. Every proposal
     and decision is an operator audit event.
   * The registry follows the committed state row after the transaction
     commits, never inside it. The control API lists installed and enabled modules with
   their schemas, accepts proposals, and records approve/reject (including a
   delegated-decision route). MCP tools
   `tessera_modules_list`, `tessera_module_status`,
   `tessera_module_propose_enable`, `tessera_module_propose_configure`, and
   `tessera_module_propose_disable` let an agent propose only; approval goes
   through the owner and delegated paths above. The desktop Administration
   workspace has a Modules page that lists modules (orphaned and broken ones
   included) with category display names, renders a form from the config
   schema (selects for enums, JSON for objects and arrays), submits
   proposals, and shows each pending proposal with its proposer, revision,
   current and proposed config before Approve; a stale proposal cannot be
   approved there.
   * **Impact before a change (review 2, H-8).** A pending proposal carries
     `impact`: the live campaigns and active standing approvals pinned to the
     module that the change would stop (people see ids; agents see counts).
     An owner approve of a stopping change needs `accept_impact: true`
     (409 `module_stops_campaigns`); the desktop shows the impact and asks for
     that confirmation. A delegated approve of a stopping change escalates
     (`stops_pinned_campaigns`, decision D-3): a delegate may not stop running
     campaigns or approve a config on an outdated plan (the Trading hook
     already refuses a superseded plan for everyone).
   * **Owner views (H-7).** Module escalations appear in
     `GET /delegation-escalations` next to campaign ones (every row carries
     `subject_kind` and `subject_id`), and the delegation detail and its
     decisions list add `module_decisions`.
   * **Withdraw and supersede (M-4).** `POST /modules/proposals/{id}/withdraw`
     (proposer or owner) closes a pending proposal as `status=rejected`,
     `approval_class=withdrawn`. Approving a proposal closes the module's
     other pending proposals (`approval_class=superseded`), since they pinned
     the old revision. No schema change; time-based expiry is deferred.
   * **Agent tools (M-5).** `tessera_module_proposals_list`,
     `tessera_module_proposal_get` (modules:read),
     `tessera_module_proposal_withdraw` (modules:propose) and
     `tessera_module_delegated_decision` (modules:decide_delegated; decides only
     inside a `module_rule`, otherwise escalates). No tool approves directly.
   * **Owner CLI (H-6, D-7).** On a headless server the owner runs
     `tessera modules list|show|proposals|proposal|approve|reject` against the
     local control API with the owner header (`--accept-impact` for H-8).
   * Every module and experiment action has a typed request and response
     model and documents its 409 codes (`MODULE_CONFLICT_CODES`; the 409
     `detail` starts with the code).

9a. **Two layers: the server and the project (schema 107).** Section 9 governs the instance: an
   approved proposal enables and configures a module for the whole server. Which projects use it is
   a second, separate choice, stored in `project_modules`:

   * Activating or removing a module on a project is a plain owner toggle, not a proposal. It needs
     no delegation and enables nothing on the server, so a module may be chosen before the server
     enables it.
   * The choice decides which modules a project shows and which its campaigns may pin. Every
     admission path refuses a spec whose `module_id` is not activated on the project
     (`module_not_activated_on_project`). The server-level pin check still applies: both must hold.
     A spec with no module pin is unaffected.
   * Removal is refused while an unfinished campaign of the project pins the module
     (`module_in_use_by_active_campaigns`). It deletes only the choice: campaigns, studies and
     results are kept.
   * A project may record a `config` for a module, checked against the module's config schema.
     Nothing applies it yet; the module runs with the server's config.
   * The migration activates each module that a project's stored campaigns, standing approvals or
     submission approvals already name, so an upgrade does not refuse their specs for this reason.
     It changes no campaign.

## What this does not do

* It does not extract a chemistry pack or rename stored `MetricCategory`
  values, `outcome_0`, or `outcome_1`. The planned relabels of the
  "Outcome 0/1 program review" UI text wait for a coordinated window with
  operator notice. Only the `dataset_ingestion` module docstring was
  relabelled; the `SplitPartition` docstring ("e.g. scaffold ids") is the
  published JSON Schema description, so it changes with the UI relabels.
* It does not add a `module_digest` column on `campaign_approvals`, or a new
  data class. Schema 99 is only the additive module-state, proposal and
  module-decision ledger tables.
* It does not implement the Action module, a live or paper broker path,
  vendor connectors, or Salad changes. It does not change Salad provider
  config, allowed licence labels, or data-policy gating. A Trading licence
  vocabulary, if needed later, stays unwired.
* It does not merge purged walk-forward or embargo membership into
  `campaign_holdout` or the existing split-lock write path, and admission does
  not yet refuse a Trading campaign whose split locks were not built by the
  policy (that needs a change to the gate-evidence split code, left for a
  later slice; `verify_policy_partitions` is the check it would call).
* No delegation preview shows `module_rule` yet; an owner signing terms
  through the API should read it in the terms.
* Binding the module digest "next to `spec_digest`" is done by putting the
  pin on the spec (so the existing approval digest covers it), checking the
  live registry at approve and standing start, and echoing the pin on the
  receipt. A dedicated approval-row column is left for a later ADR if a query
  needs it independently of the spec.

## Consequences

Control startup that goes through the CLI discovers installed research
modules and activates only those with an approved enabled row. Tests may
register modules explicitly and reset the registry. Trading and Robotics
become consumers of these hooks rather than forks of core.
