# 0194 — Experiments as one concept with types

## Status

Accepted for the slice described here (unified Experiment types, owner lock and
amendment governance for plan and gate experiments, a Trading experiment
reference, control API and propose-only MCP tools). Not yet: binding plan or
gate experiments into campaign specs, receipts, approvals or delegations;
echoing bound experiment digests on the campaign receipt; counting attempts
across experiments for a family-wise correction. (Review 2 added a desktop
Experiments page, an owner CLI, withdraw, machine-readable bars and a read-only
judge; see the addendum.) Every part that is already shipped is optional: a Trading
config without `experiment_ref` verifies and behaves exactly as before, and
existing run-experiment rows, `/experiments` responses and MCP result tools stay
byte-compatible.

Builds on [ADR 0192](0192-research-modules.md) (domain-neutral Research base,
module governance, spec pins), [ADR 0122](0122-owner-signed-approval-delegations.md)
(owner-signed delegations), and [ADR 0164](0164-sealed-role-inputs.md) (optional
v2 fields omitted from the canonical form when absent).

## Context

Tessera already has an Experiments ledger: a goal-to-decision record of a research
run, stored in `research_experiments`, served at `/projects/{project_id}/experiments`
and `GET /experiments/{experiment_id}`, and read by the MCP tool
`tessera_experiment_results`. A plan experiment states before the test what will
be measured and how the result will be read; a gate experiment states what a gate
means. Those objects were first added as a parallel `/experiment-definitions`
surface. They are the same concept as a run — types of an Experiment — and they
now share one API and one set of agent tools.

## Decision

### 1. An experiment has a type: `run`, `plan`, or `gate`

`type` is the public discriminator.

* A **run** is the existing goal-to-decision record. Its id is `experiment_*`.
  Its rows, endpoints and MCP result-tool outputs stay byte-compatible. `type`
  defaults to `run` on list endpoints, and no new required parameters are added
  to those endpoints.
* A **plan** or **gate** is a governed Research object. Its id is `rexp_*`.
  `Experiment` (in `research_experiments.py`) holds:
  * `kind`: `plan` or `gate` (equal to the public `type`); `title`; `question`;
    `universe`;
  * `dates`: `start`, `end`, `test_dates` and `look_dates` (real days,
    ascending, unique, within the window);
  * `comparison` (for example: against the baseline on the same days only),
    `statistic` (for example a daily statistic), `test`;
  * `mid_test_event_rules`, `void_day_rules`, `evidence_class`,
    `what_a_pass_would_not_show`;
  * `metric_categories` (core, or registered by an active module when proposed);
  * optional `kill_rule`;
  * `extensions`: `{namespace: object}`.

A module extends a plan or gate experiment with vocabulary only. An extension
namespace must be the namespace of an active module that exposes
`experiment_extension_model()`, and the data must validate against that model.
When no registered module owns the namespace, an installed, loadable module
whose namespace matches is used for that validation only (it is not registered,
enabled or configured), so a fresh instance can lock the plan its module's
enable proposal will name; a broken or absent package still refuses.
A module cannot change the experiment's lifecycle, governance or binding.

The content digest is the canonical digest of the validated content. Existing
run rows are not rewritten or migrated; a run has no `type` column and list
items for `type=run` do not gain a `type` field.

### 2. Lifecycle of a plan or gate: draft, then locked; changes are new versions

Three append-only tables are created with the unreleased research-module
migration. They take no schema number of their own. Unification adds no tables
and does not change the schema 93 fingerprint.

* `experiment_definitions`: id `rexp_*`, kind, first title, organization,
  creator. Immutable.
* `experiment_definition_versions`: id `rexver_*`, `(experiment_id, version)`
  unique.
  * Status is `proposed`, `locked` or `rejected`.
  * Each row holds content and digest, `amends_version`, `reason`, creator and
    decision fields.
  * A decided row can never change, and no row can be deleted (triggers).
  * CHECKs tie `proposed` to an empty decision and require a reason on every
    amendment.
* `experiment_definition_delegated_decisions`: id `rexdec_*`, reserved for a
  follow-up delegated ledger. This slice does not write it.

Rules:

* An experiment has at most one pending version.
* Until its first lock, an experiment is a draft. A rejected draft can be
  redrafted.
* After a lock, a change is a new version that names the version it amends and
  carries a reason (at least 10 characters). Content equal to the current lock
  is refused.
* Locking re-validates the content (the extension's module must still be
  registered or installed) and checks that the version it amends is still the current lock (no
  stale decisions).
* The latest locked version is **current**; an older locked version is
  **superseded**.
* Every locked version counts as an attempt (`attempts` on the experiment).
* Plan and gate locks do not interact with holdout locks or
  `gate_evidence_splits`.

### 3. Governance: the owner locks; agents propose and read

* **Propose:** a human of the instance, or an agent with `experiments:propose`.
* **Lock or reject:** only the instance owner (the owner's `human_session`, or
  the root owner credential labelled `desktop-owner`), with the same checks as
  a direct module decision.
* **Read:** a human of the instance, or an agent with `experiments:read`. An
  experiment whose versions carry any module extension is readable only by
  the instance owner and its creator (decision D-6); for everyone else it is
  absent from lists and reads return 404.
* **Withdraw:** the proposer (or the owner) may close a pending version
  unlocked (`POST /experiments/versions/{id}/withdraw`; `approval_class=withdrawn`).
* **Owner surfaces:** the desktop Administration → Experiments page lists plan
  and gate experiments, shows versions and content, and locks or rejects the
  pending version; the headless owner CLI is
  `tessera experiments list|show|version|lock|reject` (owner label
  `tessera-cli:<label>`).
* **Impact before a lock (H-8):** `GET /experiments/{id}` shows `module_refs`
  (enabled modules whose config names the experiment, with what superseding
  their version would stop). A lock that would stop pinned campaigns needs
  `accept_impact: true` (409 `experiment_lock_stops_campaigns`).

Agents can propose, read and withdraw; no MCP tool locks or approves. Delegated locking
(`experiment_rule`, `experiments:decide_delegated`) and campaign-spec binding
are deferred so this slice does not touch campaign specs, receipts, approvals
or delegations. Terms digests stay `8552e5db…` because no new optional terms
field is introduced here. Audit events are `research_experiment.proposed`,
`.locked` and `.rejected`.

### 4. Trading reads its experiment from a locked experiment

The Trading module config gains `experiment_ref`, of the form
`rexp_<id>@<content digest>`.

* It is required (maintainer, D-4; adversarial review 2, H-4). The earlier
  `experiment_path`/`experiment_sha256` settings and the EXAMPLE fallback are
  gone; `read_experiment_file(path, sha256)` only reads a private file so it
  can be proposed as a plan's `trading` extension.
* Trading's `validate_instance_config` runs on enable/configure propose, on
  approve and on every activation, so a ref that is missing, unlocked or
  superseded is refused (`module_config_refused: config_refused:<code>`; the
  code and a one-line reason come from the hook's `InstanceConfigRefused`,
  ADR 0192, and any other hook failure is the bare `config_refused`). A
  lock that supersedes the referenced version re-checks every enabled module
  after commit and deactivates Trading; `GET /modules` then shows
  `activation_problem: config_refused:experiment_superseded`, and configure
  with the new ref brings it back.
* `load_experiment(config, resolve=...)` loads the `trading` extension of the
  current locked version through `experiments.experiment_resolver(database_path)`.
  A missing, unlocked or superseded experiment is refused, and so is an EXAMPLE
  experiment.
* `experiment_extension_model()` is the Trading experiment format, so a Trading
  experiment is validated when it is proposed and again when it is locked.
* This reference does not go through campaign specs, approvals or delegations.

### 5. Interfaces

Control API, unified under `/experiments`:

* `GET /experiments?type=run|plan|gate&project_id=` — `type` defaults to `run`.
  For `run`, `project_id` is required and the JSON is identical to
  `GET /projects/{project_id}/experiments`.
* `GET /projects/{project_id}/experiments?type=` — `type` defaults to `run`; the
  default output is identical to today's project list. `type=plan` or `gate`
  lists those org-scoped experiments.
* `GET /experiments/{experiment_id}` — a run id returns today's export
  (including `?max_bytes=`); a plan or gate id returns the experiment, every
  version, and the delegated-decision ledger (empty on this slice).
* `GET /experiments/{experiment_id}/export` — the existing run export,
  unchanged.
* `POST /projects/{project_id}/experiments` — create a run, unchanged.
* `POST /experiments` — propose a plan or gate (`content.kind` is the type).
* `POST /experiments/{experiment_id}/versions` — propose a new plan or gate
  version.
* `POST /experiments/versions/{version_id}/lock` and `.../reject` — owner only.

`/experiment-definitions` is a compatibility alias for plan and gate routes
only. Its unfiltered list is still every plan and gate (not runs). Prefer
`/experiments`.

MCP, registered only when the credential holds the scope. Existing tools,
including `tessera_experiment_results`, stay unchanged.

* `tessera_experiments_list` (`experiments:read`) — optional `type` (`run`,
  `plan`, or `gate`). With no type, the list includes every type the caller can
  see.
* `tessera_experiment_status` (`experiments:read`) — one experiment by id
  (plan/gate detail, or a run export).
* `tessera_experiment_propose` and `tessera_experiment_propose_version`
  (`experiments:propose`) — plan and gate only; no lock tool.

Request and response models for plan and gate live in
`research_experiment_api.py` (`CreatePlanOrGate`, `ProposeVersion`,
`DecideVersion`, `ExperimentSummaryOut`, `ExperimentDetailOut`,
`ExperimentVersionOut`). Run requests and responses keep the existing models
and dict shapes in `experiments_models.py` / `ExperimentStore`.

Error codes:

| HTTP | When |
|---|---|
| `400` | Invalid plan or gate content; a kind change; a missing amendment reason; missing `project_id` when `type=run`. |
| `403` | Not a reader, proposer, or the instance owner. Agents cannot lock. |
| `404` | Experiment or version not found. |
| `409` | A pending version already exists; content equals the current lock; the expected version or digest is stale; the version is no longer pending; content no longer validates. |
| `422` | Request-body or query-parameter validation. |

A module resolver also raises `experiment_missing`, `experiment_not_locked`,
`experiment_superseded`, or `experiment_kind_mismatch` when a Trading
`experiment_ref` cannot be resolved to the named locked version.

## Consequences

* A test can cite exactly what was pre-registered, and a change after the lock
  leaves a reasoned, attributed, append-only trail.
* Run experiments, plan experiments and gate experiments share one API and one
  agent-tool surface, without changing existing run rows or responses.
* Existing spec (V1, V2), terms and receipt digests and the published JSON
  Schemas are unchanged.
* The module digest of Trading changes, because its code and config schema
  changed.
* Not yet: receipt echo; a desktop view of plan or gate experiments.
* Cross-experiment attempt counts for a family-wise correction live on optional
  attempt programs ([ADR 0201](0201-attempt-ledger.md)) and are not yet linked
  into campaign specs.

## Addendum: machine-readable bars and the judged version (review 2, H-5)

A gate's text fields record the bar; they are not enforced. Content may now add
optional machine-readable bars, omitted from the canonical form when absent (so
no existing content digest changes):

* `criteria` (gate only): `[{metric, comparison: ge|gt|le|lt, threshold,
  stage_key?, minimum_samples?}]`. A pass needs every criterion to hold.
* `kill_conditions` (plan only), same shape: the line of research stops when any
  holds, for example `{"metric": "trading.net_sharpe", "comparison": "le",
  "threshold": 0}`.

`POST /experiment-definitions/{id}/judge` (alias `/experiments/{id}/judge`; MCP
`tessera_experiment_judge`, `experiments:read`) evaluates a **locked** version
(default: current; a draft is 409 `experiment_not_locked`) against observed
metrics keyed `metric` or `stage_key:metric`, and returns the `version`,
`version_id`, `content_digest` and `current` it was judged against with the
outcome `pass | fail | killed | continue | incomplete | not_machine_readable`.
A missing or under-sampled metric is never a pass. It stores nothing and does
not touch receipts; a bound campaign's stored spec already pins the content
digest. Enforcing bars at campaign admission and judging a campaign's stage
metrics belong to the campaign-linkage slice; the receipt echo remains a
receipts-lane change.

## Follow-up on the experiments-linkage slice

This branch adds the deferred linkage:

* `CampaignSpecV2.experiments` binds locked plan and gate experiments. The field
  is omitted when absent, so V1/V2 spec digests stay unchanged. Admission
  (`_check_references`) refuses `experiment_missing`, `experiment_not_locked`,
  `experiment_superseded` and `experiment_kind_mismatch`. A standing start
  abandons an irreversible code and only skips on `experiment_not_locked`.
  Delegated campaign approval keeps the code as its reason. Receipts are
  unchanged (TODO: echo the bound digests once the in-flight receipt work
  lands).
* Delegated plan/gate locking: an enrolled `experiments:decide_delegated`
  caller may lock or reject under an owner-signed `experiment_rule` (`kinds`,
  and `amendments`, default false). `experiment_rule` is omitted from canonical
  terms when absent, so the terms digest stays `8552e5db…`. `max_approvals` is
  shared with campaign and module approvals. A refusal rolls back and records
  an escalation once. There is still no MCP tool that locks.
* `POST /experiments/versions/{version_id}/delegated-decision` (and the
  `/experiment-definitions` alias).

### Review 2 on the linkage branch

* **Experiment-backed required checks (D-4, H-5).** `research_experiment_checks`
  registers verifiers. `kill_rule` passes when the spec binds the current
  locked plan that the pinned module's config names (for Trading,
  `experiment_ref`) and that plan has machine-readable `kill_conditions`
  (`plan_not_bound`, `plan_not_module_plan`, `kill_conditions_missing`).
  `beat_baseline_and_null` passes when the spec binds a current locked gate
  whose `criteria` are each declared by a bound stage's `gate_evidence`
  (`gate_not_bound`, `criteria_missing`, `criteria_unmeasured`). The platform
  checks that the bar is declared and measured; that it compares against the
  baseline and the null is what the owner locked. `purged_walk_forward` still
  has no verifier, so Trading campaigns stay refused (D-2).
* **Superseded bindings (M-1).** A delegated campaign approval of a spec that
  binds a superseded version with `on_superseded: allow` escalates
  (`superseded_allow_needs_owner`).
* **Scoped rules (M-10).** `experiment_rule` gains optional `experiment_ids`
  and `namespaces` (omitted when absent; terms digest unchanged). A delegated
  amendment of an experiment a campaign binds escalates (`experiment_in_use`).
* **Delegates cannot stop campaigns (D-3).** A delegated lock that would stop
  pinned campaigns escalates (`stops_pinned_campaigns`).
* **Owner views (H-7).** Experiment escalations appear in
  `/delegation-escalations` (`subject_kind: experiment`), and the delegation
  detail and decisions list add `experiment_decisions`.
* **Agent tools (M-5).** Read-only `POST /experiment-definitions/bindings/check`
  (MCP `tessera_experiment_binding_check`) dry-runs bindings;
  `tessera_experiment_delegated_decision` (`experiments:decide_delegated`)
  decides only inside the rule.
* **Every run is an attempt (D-4).** Experiment summaries report `locks`,
  `campaign_runs` (campaigns whose spec binds the experiment) and
  `attempts = locks + campaign_runs`. The attempt ledger's
  `record_run_attempt` hook (the attempt-ledger slice) is not wired here:
  that branch carries its own schema change, and the hook needs a verified
  receipt, so it belongs on the completion path in the receipts lane after the
  ledger merges.
