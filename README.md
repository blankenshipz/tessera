# Tessera

**Run agent-assisted experiments. Keep a scientist’s record.** Tessera is being
built for computational researchers and research engineers who already have
scripts or notebooks, data, and access to compute—and want to delegate experimental
work without losing control of the method, access, cost, or conclusions.

An agent can suggest a change or produce an output; the harder research questions
are what was actually run, how it differed from the baseline, what the evidence
supports, and why you chose the next step. Tessera connects plans, permissions,
execution attempts, evidence and human decisions in a durable research ledger.
The investigation—not a chat session—is the unit you should be able to return to.

**Developer alpha · local evaluation, not a production platform.** The supported
starting point is a local control service and desktop client, with bounded CPU
execution through the maintained local Docker path (`docker-local-cpu-v1`, plus
campaigns). The Kubernetes lab profile is optional and frozen
([ADR 0033](docs/decisions/0033-freeze-over-built-planes.md)). Components for hosted agents
and model reasoning exist and are opt-in ([hosted agents](docs/hosted-agents.md)), but an integrated
agent-run investigation, general remote execution and scientific acceptance are not demonstrated.

## From a research question to a defensible next step

Consider a tabular prediction experiment: does a proposed feature transformation
improve on the existing baseline, using the same data split and evaluation method?
The **intended agent-assisted workflow** is:

1. **Establish the question and baseline.** Identify the script, input snapshot,
   environment, metric and success criterion before changing the experiment. (The
   environment digest and the headline metric are recorded as the researcher's claim;
   Tessera does not verify them.)
2. **Review one bounded intervention.** Let an agent propose the change and checks;
   you review the exact plan, approved compute target, data access, cost/exposure
   limits, deadline and stop rules. A proposal is not permission to run.
3. **Follow the attempt.** Inspect progress, outputs and failures rather than
   relying on a reassuring summary. Keep a failed run distinct from a valid
   negative or inconclusive result; record changes of plan rather than silently
   replacing the original method.
4. **Stop and return.** Request a stop when needed and distinguish the request from
   confirmed termination. Revisit the same investigation to inspect what happened
   and what remains unresolved; returning to its history should not rerun work.
5. **Review the evidence and decide.** Compare baseline and intervention, check the
   method and uncertainty, and record whether to continue, revise or reject the
   idea—with links to the supporting and opposing evidence.

The aim is less reconstruction across chats, scripts and result folders, and a
clearer account of what you knew when you made a decision. **Traceability is not
scientific validity:** a complete record, successful process or agent critique
does not establish that the method is sound or the conclusion is justified.

This end-to-end agent workflow is a design target, **not today's integrated alpha**.
Today you can use the local desktop/control service for versioned designs (a design can
record an environment digest and the headline metric, which the platform stores but does not
verify), studies,
linked measurements, a baseline-versus-intervention comparison of the recorded numbers
(difference, sample sizes and a 95% interval, never a verdict), human conclusions/corrections
(a researcher can record a continue/revise/reject decision on a conclusion, with each cited
evidence link marked supporting, opposing or unstated; this is a record, not a verdict or
approval) and exports. Bounded CPU execution
uses a separate API/operator handoff; integrated planning, execution and agent
critique remain unverified. See [capabilities and limits](docs/implemented-capabilities.md)
for the implemented boundaries and the [tabular starter](docs/tabular-starter.md)
for the bounded baseline/intervention path. The intended compute target can be
outside the laptop, but demonstrated laptop-local execution does not prove
independent-host or laptop-off operation.

## A look inside

Actual Electron renderer and real isolated local backend with explicitly synthetic
UI test records. The credential picker is substituted; **no experiment execution
or model calls**. Scientific validity is not assessed. These renderer captures
are not native OS-picker proof.

### Record the experiment design

![Experiments workspace with a controlled test design, goal and success criterion](docs/assets/alpha-design.png)

An immutable design records intent, not execution authority. Provenance and prior
designs remain available without crowding the current research question.

### Keep uncertain observations visible

![Synthetic human-reported failed and inconclusive observations, with no execution observed](docs/assets/alpha-results.png)

Historical failure and current uncertainty remain attributed to human-reported
observations. No operation or scientific success is inferred from these records.

### Separate proposals from authority

Research MCP reads use `tessera_list_research_proposals` and
`tessera_read_research_proposal` for project/study/experiment proposals, including
immutable payload/digest and promotion state. The legacy `tessera_list_proposals`
and `tessera_read_proposal` tools cover task-plan proposals only. Both families
require scoped read authority; reading never promotes a proposal or permits execution.

![Plans and decisions workspace with a durable zero-budget record-only test draft](docs/assets/alpha-review.png)

The test draft survives reload and reconnect without replay. Drafting and human
approval remain distinct from execution admission, dispatch and scientific review.

## Platform map

- [Architecture overview](docs/architecture.md): the services, their state and who may decide what.
- Agents: [hosted agents](docs/hosted-agents.md) that Tessera runs, the
  [MCP client contract](docs/mcp-client-contract.md) for your own agent client, the
  [delegated approver](docs/delegated-approver.md) and the [A2A peer](docs/a2a-peer.md).
- Data: [research data connectors and dated rows](docs/research-data.md), and the optional
  [Trading module](docs/trading-module-v1.md) (research and backtest only).
- Operations: [upgrading to v0.153.0](docs/operations/upgrade-to-0.153.md) and the full
  [documentation index](docs/README.md).

## What you can evaluate today

The [quickstart](docs/quickstart.md) follows this bounded local journey. Execution
is a separate API/operator handoff, not a one-click desktop operation. The desktop has
admit, dispatch-authorize and resolve (labelled "Record human outcome") forms for the frozen Kubernetes lab path
(`desktop/EXECUTION.md`); its dispatch profile is a fixed lab profile, not derived from targets.

```mermaid
flowchart LR
  A[Connect to local service] --> B[Project and versioned design]
  B --> C[Separate human approval and execution grant]
  C --> D[Operator admission and CPU baseline dispatch]
  D --> E[Measurements and quarantined artifacts]
  E --> F[Review retention and separate custody release]
  F --> G[Exact result bytes and bundle record export]
  G --> H[Reconnect to durable records]
```

### Agent-assisted research: components, not an integrated demonstration

```mermaid
flowchart LR
  A[Agent proposes bounded plan] --> B[Human reviews exact revision and scope]
  B --> C[Grant and admission checks]
  C --> D[Direct Agent Sandbox adapter]
  D --> E[Persist outputs under custody rules]
  E -. Integrated reasoning and critique unverified .-> F[Agent critique proposal]
  F --> G[Human decision in research ledger]
```

Proposal/review records and the opt-in [direct Agent Sandbox adapter](docs/agent-sandbox.md)
have isolated component tests. The adapter targets upstream **v1.0.6** one-shot,
network-none Sandboxes. An opt-in, off-by-default allowlist egress-proxy profile ([ADR 0034](docs/decisions/0034-governed-sandbox-egress-and-dataset-staging.md)) is implemented for local Docker (phase 1) and, as a narrow exception, for the Agent Sandbox (phase 2), with default tests only and no live network or cluster run. Salad input delivery (phase 3) is design only. The adapter does not replace batch Jobs. No live CRD/controller or
Sandbox runtime acceptance is claimed. Warm pools, read-only source integration,
input/reasoning credential delivery and a complete agent reasoning/critique loop
are not available in this demonstrated journey. A service credential such as a model API key is installed as root-owned systemd credential files read from standard input (never an argument or environment variable), with a receipt that records only the reference and a fingerprint; the service's existing start-up checks admit or refuse it ([service credentials](docs/service-credentials.md), [ADR 0093](docs/decisions/0093-service-credential-install.md)).

### Campaigns (ADR 0038)

A session can submit a typed [campaign spec](docs/campaigns.md): a digest-pinned DAG of
stages with a budget cap, retries for transient failures (including an opt-in, bounded automatic
retry when the infrastructure killed the container or the stage stopped on a resource limit,
counted in the approved digest and worst-case exposure,
[ADR 0058](docs/decisions/0058-infrastructure-retry-of-stages.md),
[ADR 0067](docs/decisions/0067-resource-limit-stops-are-infrastructure-retries.md)), data classes and stop
rules. One human approval of the exact digest lets the in-process runner drive every step
(including staging one stage's outputs into the next) through the existing checks. A
terminal campaign has an operational receipt, not a scientific verdict.

**Standing approvals and scheduled starts.** A human can instead make one decision for a
whole recurring or chained run: a [standing approval](docs/decisions/0042-standing-approvals-and-scheduled-campaign-starts.md)
binds one exact spec digest to explicit caps (starts, total budget, per-start budget,
interval, concurrency, a window of at most 30 days) and optional retries and a follow-on
campaign. The runner then starts campaigns inside those caps with no new approval per start.
Each start re-checks, in one transaction, that the creating credential is still live, the
digest, references, data classes and provider trust (which can only narrow), and the project
spend limits. A start is an ordinary campaign with an approval marked `standing_approval`
that names the standing approval, so it is audited and appears on the receipt. Only a human
creates or revokes one (agents cannot); revoking stops new starts, and running campaigns can
be cancelled separately. A standing approval grants nothing a human approval would not: the
same budget cap, expiry, data-class and trust checks apply, and it never resolves a Salad
review for a person. `tessera serve --no-campaign-scheduler` turns scheduled starts off.

**Grant lifetime.** A stage's execution grant must outlive its `max_duration_seconds` by a
settle margin, or the spec is refused with a clear reason. The runner starts a grant's
lifetime only when a provider slot is free (a worker's `worker_slots`, default one), so
queue time never eats it, and an expired campaign grant whose run has a confirmed exit and
a recorded cost is reconciled automatically (credited to the campaign's actor) so it cannot
hold a slot forever; it never settles without that evidence (see
[ADR 0048](docs/decisions/0048-grant-lifetime-and-slot-release.md)).

**Gates between campaigns and a program budget.** An approval (or a standing approval, on
every start) can carry an `unlock`: it names an earlier campaign in the same project and is
admitted only if that campaign has a recorded human gate `go`, or a platform-computed
paired-delta outcome (per-seed differences of typed metric records, with a confidence
interval) inside an allowed set that a human pre-registered. The check runs in the
admission transaction, fails closed on anything missing, unresolved or unpaired, and is
recorded on the receipt. A later human `no_go` vetoes further starts. The gate record is
human-only: agents and workers cannot write it, and a go counts only when a person's
session recorded it (an owner credential with an automation label cannot unlock). `tessera serve --program-budget FILE` adds an
operator cap on the money committed across campaigns; it only narrows the existing caps. See
[ADR 0045](docs/decisions/0045-campaign-gates-program-budget.md). A gate is a human
direction or an arithmetic outcome, never scientific acceptance. A v2 stage whose approved
spec declares `gate_evidence` (a human-created split lock, a seed and metrics, with retries
off) gets its split bound and its metrics recorded by the runner under that approval, so the
chain can run unattended ([ADR 0049](docs/decisions/0049-campaign-gate-evidence.md)); the
records are measured numbers, `not_assessed`, and the gate decision itself stays human. A requirement can also
carry a fail-closed `measurement` condition on one number in the earlier campaign's terminal
receipt; it narrows the go or outcome and never replaces it
([ADR 0051](docs/decisions/0051-measurement-unlock-predicate-and-go-authority.md)). By default
only a person's session records the go; `tessera serve --accept-automation-gate-go` lets an
operator also count an owner credential's labelled-automation go (the receipt keeps its class).
A v2 stage output of kind `evidence_rows` (per-variant, per-seed metric rows over a
pre-registered grid and split lock) is ingested by the platform itself, so a paired gate over a
stage that trains both arms needs no transcribed numbers
([ADR 0052](docs/decisions/0052-campaign-evidence-rows.md)).

**Sealed holdout scoring.** A v2 stage can be a final `evaluation` stage that runs the spec's
pinned scorer image on private labels from custody and records its metrics on the receipt. When
it declares a sealed `holdout` (a snapshot or artifact input pinned by content digest, and a
claim scope), the platform opens that partition at most once per project, digest and scope: the
runner records a durable claim after every stage it depends on succeeded and before the labels
are released to any worker, refuses every later claim (at submit, at approval and at the claim
itself), and keeps the claim as `scored` with its metric values or `spent`. Claims cannot be
deleted or reopened, a holdout stage is never requeued once its claim is open, and from then on
the partition is sealed from the first approval that declares it: no other stage receives it,
and no other campaign takes the holdout stage's outputs, as an artifact or a staged snapshot
(re-checked before every input release). The labels stay non-public, so they reach only registered, trusted
providers and never the public internet (ADR 0047). `tessera_campaign_holdout` and
`tessera_campaign_holdout_claims` read the claims; nothing reopens one
([ADR 0068](docs/decisions/0068-sealed-holdout-evaluation-stages.md)).

**Providers and chaining.** A v2 spec names a compute *provider* and *runtime* per stage, up
to 64 stages. `local-docker` is built in (`tessera-worker development-poll` supplies the
container execution; its memory and scratch limits and its container uid:gid are operator settings in the
poller config, never plan fields (a stage may request more scratch than the default only up to the
operator's ceiling, refused at admission when above it,
[ADR 0059](docs/decisions/0059-operator-scratch-ceiling.md)); on native Linux the container runs as the poller's own
uid:gid by default so the 0700 output workspace stays writable), `self-hosted` runs the same worker on a server you operate, and
`salad` stages are refused unless the operator supplies Salad profiles (a billable,
opt-in third-party path; a profile is a GPU class or a CPU-only container with operator rates, so a
stage that needs no GPU does not take one, [ADR 0062](docs/decisions/0062-salad-cpu-only-profiles.md)).
A local-docker CPU stage that reads pinned snapshot and pinned artifact inputs can list such a profile as an
`alternate_providers` candidate with `{"adapt": {"profile": NAME}}`: submit expands it, from the
stage and the operator's profile, into the explicit Salad workload a person approves by digest,
and refuses a stage over a Salad limit or with a non-allowlisted image, naming the exact profile
entry to add or the provider-trust entry to merge (provider trust stays the operator's explicit policy; images are
still operator-built and pinned by digest, Tessera builds none;
[ADR 0076](docs/decisions/0076-salad-cpu-stage-adapter-and-cpu-runtime.md),
[ADR 0077](docs/decisions/0077-campaign-prep-from-the-spec.md); fakes only, no live
Salad run of an adapted stage). A vendor is a plugin: the operator's
`--campaign-providers` file names it (entry point group `tessera.campaign_providers` or a
dotted module) and gives it a config section, so adding one never edits the runner.
Providers and their profiles are added, updated and listed through one validated, audited operation
(`tessera providers`, the control API and operator-enabled MCP tools; no secrets, credentials by
reference, unknown providers refused, [ADR 0081](docs/decisions/0081-validated-provider-registration.md)).
Through the API a human manages only its own organization's Salad profiles (checked against the
database), and deployment-wide entries (local-docker, self-hosted, plugins) need the deployment's root
owner. A change applies at the next start, and a launch never runs on the old values: the
files `tessera serve` read are fingerprinted at start (and, since ADR 0313, the executor config and
the executor profiles file it names), and a Salad stage whose operator provider, profile, trust or
executor file changed since (or whose profile differs from the executor's own copy named by
`--salad-executor-config`) does not launch; a run already started is untouched. A changed, removed,
unreadable or invalid control file holds the stage (ADR 0304: `campaign.stage_waiting_operator_config_stale`,
listed under the stage's `waiting` in status, reason `operator_config_stale`): no attempt number is used,
nothing is reserved or sent, and the hold clears by itself once the files match the config read again
or the service restarts on the fresh files. The first time each stale state is seen, control logs one
warning naming the changed paths. Only an executor profile copy that differs while control's files are
fresh (already at start) is still refused (`operator_profile_mismatch`); one edited after start holds. Provider trust remains operator-edited.
Descriptors are validated at registration. `--provider-trust` sets which data classes each
provider's worker may receive (public only by default); a provider entry may also list
`allowed_license_labels`, and a stage whose inputs (or the data they derive from) carry any other
licence label is refused for that provider, fail closed
([ADR 0113](docs/decisions/0113-license-placement-guard.md)). For example, research-only data
labelled `non-commercial` runs on a rented provider only once the operator names that label in the
provider's `allowed_license_labels`, and removing it reverts that for every stage not yet placed
([licence labels](docs/license-labels.md)). With the owner-set mode
`all_registered_providers` (ADR 0047), agents and specs route any data class among the
configured, registered providers without a per-run approval; data never goes to the public
internet or an unregistered destination in any mode, because non-public inputs cannot use
egress or workload fetch hosts and every transfer is recorded on the receipt (the egress
proxy journals a tunnel when it is admitted and again at close, so an interrupted tunnel is
recorded with unknown bytes rather than missing, [ADR 0057](docs/decisions/0057-egress-tunnel-opened-record.md)). A stage's own code is a content-addressed input too: a stage may name one of its snapshot inputs as
`code_input`, so private code reaches any provider as a digest-pinned input in a generic deps-only image
instead of being baked into an image pushed to a registry, and the receipt records the code and image
digests and the delivery ([ADR 0095](docs/decisions/0095-stage-code-as-input-artifacts.md)); the code input does not count toward a stage's limit of 8 data inputs ([ADR 0121](docs/decisions/0121-code-input-outside-stage-input-limit.md)). A stage input is a snapshot, the
declared output of an earlier stage (any provider; bound to its recorded digest when the dependent stage starts, with data-class and licence routing re-checked on the resolved artifact and closed refusal codes, [ADR 0140](docs/decisions/0140-late-bound-stage-output-inputs.md)), or an `artifact` pinned by campaign,
stage, output and sha256 from an earlier campaign (or a `receipt_output` reference to a value on a succeeded campaign's receipt, resolved and pinned at submit, [ADR 0080](docs/decisions/0080-campaign-inputs-from-a-predecessor-receipt.md)); every input and output is indexed in
`campaign_stage_io`. A stage may also list ordered `alternate_providers`; the runner then places
each attempt on the first candidate that is registered, enrolled for the project, trusted for the
stage's inputs, within the per-run cap and the remaining campaign and program budget, and has a free
slot, so independent stages run concurrently on different providers. Otherwise it waits or fails as
a single-provider stage would; it never picks a provider the approved spec does not list. The choice
and each skipped candidate's reason are on the receipt and in `tessera_get_campaign`, and
`tessera_steer_campaign_placement` can pin or exclude candidates. ADR 0058's reroute targets
are part of the same list, used only for an infrastructure retry ([ADR
0060](docs/decisions/0060-capacity-aware-stage-placement.md)). An attempt that provably never
started on its candidate (no start effect on its route) and settled at exactly zero moves the
stage to the next eligible class (a Salad stage's `alternate_profiles`, one GPU class each) or
candidate, with every check re-run, at most `retry.max_class_fallbacks` times (off by default; each
move's hold counts in the approved worst case, and no scientific retry is used), each move a
`campaign.salad_profile_switched` event (from and to profile, closed reason, attempt id, `started`
and `spent` false) on the timeline and the receipt; when none is left the stage fails closed as
`class_fallback_exhausted`. A Salad CPU profile may also list operator `fallback_profiles` (other country or size, same worker
and tenant, checked at load; [ADR 0191](docs/decisions/0191-salad-cpu-fallback-and-concurrent-frames.md)): after the spec's own alternates the
stage moves to the first one whose worst-case hold fits the stage's approved hold, only under the same pre-start rule and only up to
`retry.max_class_fallbacks`, each move receipted with its `source`. Anything that may have started or been billed keeps the failed or
unknown path and never changes class: a stage whose run ended unstable is held for a person's
retry decision (`post_start_switch_refused`, named as `salad_profile_decision` in the stuck
view's evidence), and a paired gate comparison never pairs attempts that ran on different classes (ADR 0060
addendum, [ADR 0169](docs/decisions/0169-salad-profile-fallback-policy.md)). An operator rule in the provider file
can put a preferred provider (a Salad CPU or GPU profile) first for long, large-scratch or
`heavy`-tagged stages, among the candidates the spec already lists, with the host as fallback
([ADR 0070](docs/decisions/0070-salad-first-placement-preference.md)). With no matching rule, a built-in default policy orders a stage's approved alternates by what the stage declares (heavy work, by declared memory, expected runtime or tag, tries a remote CPU candidate first, GPU a remote GPU one, internet-fetching work keeps remote candidates last, and a stage with no such signal keeps the order its spec wrote), only among destinations the spec already lists, with every check intact and the decision on the receipt; the operator can turn it off ([ADR 0088](docs/decisions/0088-default-placement-by-stage-class.md)). Each attempt is settled once through
a single settlement path with a closed basis enum, and a finished or failed attempt releases its
hold immediately.
Outputs above 16 MiB, such as model weights, use chunked [large-artifact custody](docs/large-artifacts.md):
one sha256 over the whole file, 4 MiB chunks, bounded memory, and an operator-configurable
ceiling (default 8 GiB per artifact). A Salad stage's guardian input path follows the same bound and is tested against a fake control serving a virtual 3 GiB artifact; no live Salad pull of that size has been run, and a Salad stage's own outputs stay at 16 MiB.
Example systemd units for the poller, Salad executor and guardian are in
[`deploy/systemd`](deploy/systemd/README.md).
A person can record an approved submission (a reviewed spec digest or a failed campaign to rerun);
the optional `tessera-submit-runner` then turns pending records into campaigns on a schedule, only
on a host whose operator admitted it (it then starts with `tessera.target`) and when
`tessera serve --agent-submissions --agent-submission-kill-switch <marker-file>` is set (the
serve command refuses to start with the first flag and not the second; while the marker file
exists, or its state is ambiguous, every approved-submission consume is refused)
([ADR 0143](docs/decisions/0143-agent-loop-submits-owner-approved-campaigns.md)). It runs no model and
approves nothing.
A person can also sign a delegation (a program, a budget ceiling, a per-run cap, allowed providers and
gate rules) under which the platform approves a submitted campaign or records a gate go or no-go for a
human or an enrolled agent only when the written rule is met, each decision on a receipt that cites the
delegation, and asks the owner for anything outside it
([ADR 0122](docs/decisions/0122-owner-signed-approval-delegations.md)). A delegated approval never
comes from the agent that proposed the campaign: the submitting principal and every run of the
submitting agent-run tree are refused `self_approval`, and an approver the platform cannot tell apart
is refused `self_approval_undeterminable`; both are escalations that leave the decision with the owner.
An optional separate service, `tessera-approver.service`, asks for delegated approvals under its own
credential, and `GET /projects/{id}/unattended-authority` shows what may run unattended and what needs a
person ([ADR 0353](docs/decisions/0353-delegated-approver-service.md)). A delegation that also
carries a review rule lets the runner clear a Salad stage's review stops at start (a deferred
campaign included) inside that rule, citing the delegation, and leaves anything outside it with a
person ([ADR 0150](docs/decisions/0150-deferred-launch-delegated-preclear.md)).

Clients direct campaigns through `tessera_mcp`: `tessera_submit_campaign` takes v1 and v2
specs (providers, artifact inputs, chaining); `tessera_list_campaigns`,
`tessera_get_campaign_receipt`, `tessera_campaign_report` (a plain-words read of one campaign or a time window, [ADR 0115](docs/decisions/0115-plain-words-campaign-report.md)), `tessera_list_snapshots`, `tessera_get_snapshot` (one snapshot's file list, [ADR 0126](docs/decisions/0126-mcp-snapshot-file-list.md)), `tessera_campaign_outputs`,
`tessera_campaign_logs`, `tessera_campaign_stage_status` (per stage: placement, what it waited on, latest attempt and executor lease and heartbeat state and the latest control refusal of a worker step from any provider, as codes, ages and counts), `tessera_campaign_budget` and `tessera_project_spend` (the operator's
project limits and campaign totals) read recorded state under separate
scopes. Steering tools ([ADR 0055](docs/decisions/0055-mcp-steering-tools.md)) dry-run a spec
(`tessera_validate_campaign_spec`), render a spec from a template plus values and validate or submit it (`tessera_render_campaign_spec`, `tessera_submit_rendered_campaign`), read the receipts and gate decisions of up to 20 campaigns at once (`tessera_campaign_wave_receipts`; [ADR 0124](docs/decisions/0124-mcp-operator-loop-tools.md)), build a retry spec for the stages that did not succeed
(`tessera_prepare_stage_retry`), re-run a failed campaign as a new submission that reuses its
succeeded outputs by digest and is linked on the receipt
(`tessera_rerun_campaign`, [ADR 0069](docs/decisions/0069-rerun-a-finished-campaign.md)),
show held grants and releases (`tessera_campaign_grants`) and
only reduce authority (`tessera_reduce_campaign_budget`, `tessera_revoke_campaign_release`).
Pause and resume (new reservations only; running attempts finish), a per-campaign
concurrency limit (raised or lowered within the project, operator and Salad route-width
layers; a limit a person set is raised only by a person;
[ADR 0254](docs/decisions/0254-configurable-route-limits.md), read with
`tessera_campaign_concurrency_limits`) and cancelling a single stage
([ADR 0061](docs/decisions/0061-campaign-pause-concurrency-stage-cancel.md):
`tessera_pause_campaign`, `tessera_resume_campaign`, `tessera_limit_campaign_concurrency`,
`tessera_cancel_campaign_stage`) are recorded as events and on the receipt; approval, cap or
concurrency increases and grant reconciliation stay human. An operator may also start the
server with `--agent-loop-marker PATH` (and `--agent-loop-ledger PATH`) to expose
`tessera_agent_loop_status` and `tessera_pause_agent_loop` for the standing agent loop's local
kill switch ([ADR 0089](docs/decisions/0089-mcp-agent-loop-pause-and-status.md)): pause only,
no resume tool (a person deletes the marker), and it cancels nothing in flight. A pause can also be
recorded on the platform (`POST /projects/{id}/agent-loop/pause`, scope `loop:pause`): a request
record, not proof the loop stopped. A human still
approves the digest and stages snapshots; an operator may enable `tessera_approve_campaign` on a
separate `--approval-tool` server that holds a person's own session credential, which also registers `tessera_record_gate_decision` (the control API
still refuses any agent credential and applies every admission check and cap). A $0 end-to-end smoke of this steering path against a running Tessera (dry run by default;
`scripts/mcp_steering_smoke.py`) is described in [docs/mcp-steering.md](docs/mcp-steering.md), with a companion check that steers a RUNNING campaign (report, pause while a stage runs, resume, a gate decision) through the same tools (`scripts/mcp_steering_running_check.py`). The smoke's owner-run credential command also ensures a tiny synthetic public snapshot, so it needs no human staging step, and it finds the control state directory from `TESSERA_CONTROL_STATE_DIR` or the host's deploy plan instead of a typed path.
See
[docs/mcp-campaign-client-path.md](docs/mcp-campaign-client-path.md).
Every tool an agent can reach (platform routes, these MCP tools and module operations) is one
entry of the agent tool registry ([ADR 0201](docs/decisions/0201-agent-tool-registry.md)), with
a permission tier (`owner` tools are never loop-callable), a deny-by-default per-run allowlist
pinned by digest, single-use preview/commit for the reference mutating tools and a
per-organization `as_of_cursor` for campaign status and result reads; `tessera mcp manifest --out FILE` writes the manifest.
An agent loop runtime ([ADR 0203](docs/decisions/0203-agent-loop-runtime.md)) calls those tools
in an open loop with step, cost, time and stuck guards, a per-run stop and a global kill, and an
append-only, hash-chained run log it can resume and replay from. `tessera agent-run start
--fake-script FILE` runs it locally with a scripted fake provider only. The opt-in
`tessera-agents.service` hosts named agents on the same runtime, with a live model only when the
operator admitted one ([hosted agents](docs/hosted-agents.md)).

Clients can also request a research or review job (`tessera_submit_review_job`) and read its findings
(`tessera_list_review_jobs`, `tessera_read_review_job`, `tessera_list_review_findings`,
`tessera_read_review_finding`; [ADR 0084](docs/decisions/0084-research-review-journeys.md),
[docs/mcp-review-jobs.md](docs/mcp-review-jobs.md)). Inputs are `{snapshot_id, digest}` only: control checks
the snapshot in your project and derives its data class from the stored record. Submit is refused unless the
destination is an operator-attested model destination, the tier and budget are within policy and the derived
classes are listed for it; none is enrolled by default, so every submit stays refused until an operator enrolls
one (a separate destination class, not a public-internet exception). The control plane records jobs and
findings but runs no model itself and sends nothing anywhere, so a job with no runner attached stays `queued`.

Findings are a proposal, not a verdict: only a person accepts or rejects one
(`tessera_resolve_review_finding`, on a separate `--review-decision-tool` server; an agent credential gets
403), and resolving never approves or changes a plan, campaign or gate. By default the person rule applies to
findings ingest and runner calls as well as to resolve: where a person is an enrolment root, a credential that
shares a root with the job's submitter cannot post its findings, and one that shares a root with the submitter
or with whoever posted them cannot resolve them (403 `same_person`). Only the root owner issues agent
credentials, so agents and sessions the owner creates all share the owner's root: in default mode an
owner-enrolled agent cannot post findings for a job another owner-enrolled agent submitted. A job submitted by
an owner-enrolled agent or the owner's own session can never receive findings in default mode. Alternatively
the operator starts the server with `--review-single-owner` (off by default), which refuses only the identical
principal; every decision then records `separation_basis: single_owner_opt_in` (otherwise `distinct_person`; `legacy_unrecorded` only marks a decision made before the basis was recorded)
and the status shows `review_single_owner`.

A second person can be enrolled by the owner (`POST /people`,
[docs/people-enrollment.md](docs/people-enrollment.md); `tessera_enroll_person` on a separate
`--person-enrollment-tool` server). Their credential lasts at most 7 days: a person's root credential must
carry a non-NULL expiry within 7 days, and a parentless session is valid only with an enrolled-person row.
That person has their own root, cannot issue credentials, enrol people or act as owner, and can resolve
findings. Only an agent holding `review:findings` can post findings, and only the owner issues agents, so the
complete default flow needs three roots: an enrolled person submits, an owner-enrolled reviewer agent posts,
and a second enrolled person resolves. With one person enrolled nothing completes; a person's own agent path
does not exist yet, which is an open question in the ADR.

Owner access is decided by the authenticated credential, not by a request header
([ADR 0202](docs/decisions/0202-owner-access-from-principal.md)). Every control route is classified in
one route access table; an owner route admits only the root owner credential or an enrolled person's
session (module checks such as root-only credential issue still apply), and refuses agent, worker,
external-agent and smoke-approver credentials with `owner_route_denied`. `X-Tessera-Automation` only labels
an owner's decision; a non-owner credential that sends it is refused with `automation_label_not_owner`.
Agent-side processes that drive the control plane with a configured agent token (the reasoning supervisor,
the A2A reasoning bridge and peer service, the campaign submit runner, the stuck-finding loop and the
research service's role adapters) check who the token is at every start and exit 78 with
`owner_credential_refused` before any write when it is an owner principal's.

A `code_review` job ([ADR 0092](docs/decisions/0092-code-review-jobs.md)) reviews a content-addressed
head snapshot or a base-to-head diff against a pinned rubric, with the digests bound to the job's
inputs. A separate runner executes it on the registered model destination (host-wide concurrency
bound, free-memory admission, one retry if the model process vanishes); the result is numbered
findings, an advisory verdict (`MERGE`, `MERGE-WITH-FOLLOWUPS`, `CHANGES-REQUIRED`) and a model-call
receipt bound to the job's inputs, with a receipt kept for every attempt. The runner starts only
Tessera's built-in child, which calls the Messages API through the allowlisted client with an
API-key credential held by reference, and the first run needs an operator-written policy
([example](docs/examples/code_review_policy.py)). A verdict never merges or approves anything, and
with no runner configured the job stays `queued`. No live model call is part of the default tests.
A review can be submitted for a branch of an operator-mapped local bare repository
([ADR 0108](docs/decisions/0108-code-review-submit.md), `tessera_submit_code_review` or
`tessera-review submit`): only changed files are snapshotted, only listed focused tests are named,
a re-review checks only listed findings (at most 3 rounds), and the verdict and findings are written
to the job receipt.

**Credential expiry (Salad).** A Salad management credential has a fixed lifetime. Tessera reports each
credential's state and expiry (metadata only, never the value), refuses or fails a stage that needs an
expired or revoked one up front with a recorded reason, and the owner of the private credential directory
rotates it with `rotate` or `renew` (the same key, at most 24 hours ahead per call) on the enrollment
tool, from a terminal and not through any API ([ADR 0103](docs/decisions/0103-credential-expiry-health.md),
[credential health](docs/credential-health.md)). `tessera credentials reenroll` re-enrolls an
expired credential from standard input (the only place a secret is entered), and the read-only MCP tool
`tessera_credential_reenroll_command` shows an agent the exact command for the owner to run, never accepting
a secret ([re-enrollment](docs/operations/credential-reenrollment.md)). Worker enrollments are reported
the same way: each registered worker credential's renewable expiry and seven-day bound, with a
warning a day before the bound, a critical alert six hours before it (or when renewals stop), and
one operator audit event per crossing; a development poller whose credential is rejected backs
off and reports itself degraded instead of retrying every poll
([ADR 0240](docs/decisions/0240-worker-enrollment-rotation.md)).

**What still needs a human (Salad stages).** By default every Salad stage stops for a
person at its source assessment and at each attempt's plan and source-use reviews; a bare
approval never implies otherwise. A human may opt in, per stage, by putting a `preapprovals`
entry in the approve body ([ADR 0044](docs/decisions/0044-salad-review-preapproval.md)),
never in the spec: it binds the exact digests of those reviews (see them with
`tessera campaign preapproval-digests`) and per-attempt and total cent ceilings. The runner
then resolves a review as `campaign_delegated` only when the content recomputed from the
stored row equals a bound digest, the entry is unexpired and the ceilings hold; any
mismatch, expiry or overrun leaves the review for a human. A changed spec, source or
provider needs a fresh approval and a fresh entry; an entry may name one of a stage's Salad
`alternate_providers` (`provider`), so a stage placed there is covered within the same digests
and ceilings ([ADR 0066](docs/decisions/0066-preapproval-covers-salad-alternates.md)); an
operator profile can only narrow this
(`preapprove_reviews: false`). Provider trust and the data-class guard still apply, and
every delegated review is cited on the receipt with the approval id. A campaign approved under
an owner-signed delegation with a review rule gets the same exact-digest pre-approval recorded by
the runner at the stage's first review stop, bound to and citing that delegation
([ADR 0150](docs/decisions/0150-deferred-launch-delegated-preclear.md)). So does a campaign the owner
approves directly while naming one of their own such delegations (`review_delegation_id` in the
approve body): the platform then resolves that approval's per-run source assessments and plan and
source-use reviews on the owner's behalf, inside the delegation's review rule, caps, providers and
expiry, re-checked at every use; outside it the review stays with a person. A person is still
required for: approving each campaign digest (and each re-approval), staging inputs with
their public declaration and code approval, gate go, conclusions, exports, publication and
data classification (never pre-approvable), recording compute charges, reconciling orphans
and blocked campaigns (except an attempt whose worker reported a refused launch with no
container, zero cost and no receipt, which the runner reconciles itself and records as no
evidence, bounded at two identical repeats per stage; a reboot or an unreported start still
needs a person, see
[ADR 0046](docs/decisions/0046-automatic-not-started-reconciliation.md); an attempt whose
provider proves no create or start was ever claimed, which the runner reconciles at zero and
re-queues, at most `--campaign-unclaimed-autoreconcile-limit` times per stage (default 2; a
campaign may apply that times its stage count), see
[ADR 0157](docs/decisions/0157-unclaimed-attempt-automatic-reconcile.md) and
[ADR 0216](docs/decisions/0216-limbo-states-automatic-exits.md); a Salad attempt still waiting
for its compute charge an hour after a person was asked, which settles at the guardian's bound
(its hold, provisional) when the guardian's own record shows the frame closed, or else blocks
its campaign once until the charge is recorded; and an attempt whose
worker confirmed the exit with no contradiction, which the runner resolves, releasing its grant
and slot and never recording a pass (and not while its outputs are still arriving; a stalled upload, or one past the hold ceiling, no longer holds it), see
[ADR 0053](docs/decisions/0053-resolve-attempts-on-confirmed-exit.md) and
[ADR 0064](docs/decisions/0064-hold-an-exited-attempt-while-outputs-upload.md)),
and anything the delegation declines, including an over-budget
attempt, an unclear billable frame or a guardian disagreement. A stage refuses to start
(`deadline_too_short`) when the remaining approval or credential window cannot hold its
maximum duration plus the settle margin, and an ambiguous billable frame is never settled
automatically (on a guardian-bounded or provider-billed basis) without a guardian verdict;
a human-recorded charge or reconcile can still settle it.

**Stuck campaigns.** The control plane flags campaigns that need attention (blocked, paused with a
lapsed delegation, an attempt with an unknown outcome, stale execution leases, no live runner, or
no change past a configurable age) with a reason code, a suggested next action and a receipt, and
shows them through `tessera_mcp` and to the standing agent loop as candidate work. The detector
only records: it never cancels, resumes, resolves or retries anything, and a person or existing
policy still decides ([ADR 0091](docs/decisions/0091-campaign-stuck-detector.md); the agent-loop
work source is run by `tessera-stuck-loop`, a runner that is disabled by default and started by hand;
it reads findings and records a `stuck_offered` receipt for each (with the opt-in `ack_on_offer` it also
acknowledges an offered finding, a write that needs the `campaign:cancel` scope), and a person still acts;
[ADR 0132](docs/decisions/0132-stuck-loop-runner.md); nothing here has run against a live
deployment).

## Quickstart

### Opt-in Salad GPU execution milestone

The separate trusted-server single-container GPU transport, guardian/custody and
secure-file live-check composition have local implementations, not deployed/live
GPU acceptance. Default/fake APIs stay disabled. Run
`.venv/bin/python -m tessera_control.salad_live_check` for a zero-read/network/effect
readiness report. Actual execution uses explicit `--run --server-config PATH
--receipt-directory PATH` on the trusted Linux server, with existing exact human
authority and approved financial scope; unknown rate or unresolved exposure blocks
new work. Published-rate estimates are not actual billed-cost proof or hard caps.
See the [Salad runbook](docs/salad-proxy.md#first-gpu-journey-setup-versus-normal-operation)
for one-time setup, normal execution, confirmed stop and same-record reconnect. Routes
that carry owner-approved private code reuse one owner-enrolled executor enrollment
(`scripts/executor_enrollment.py`) whose worker principal is listed in the
[provider trust](docs/provider-trust.md#stable-executor-route-setups-that-mint-principals)
file. `--existing-project` enrolls an executor of any provider into a project that already
exists, so one campaign can mix CPU and Salad stages with their data and receipts together
([ADR 0056](docs/decisions/0056-executor-enrollment-into-an-existing-project.md)). Control issues worker credentials for at most 24 hours, renews them only up to
seven days after issue, refuses them at use time past that point and never revives an
expired one, so the enrollment needs a renewal
at least daily and a rotation within the week; it is revocable at any time. The same worker credential is the only authority the Salad executor uses to cancel its own routes (reduce-only, own routes, recorded as `cancel_authority: executor_worker`); no human session credential is issued or configured for it ([ADR 0075](docs/decisions/0075-executor-worker-credential-cancels-own-route.md)).

The source also implements an experiment-parent admission ledger (up to
USD50), atomic full-grant reservations and a derived control-to-guardian binding (the current
schema number is `LATEST_SCHEMA_VERSION` in `src/tessera_control/migrations.py`).
Unknown costs block admission; cancellation and stopped status do not release
liability. These local implementations neither migrate a running service nor prove
provider billing bounds, native Salad grants or a completed Tessera research job.

### Local desktop/control setup

Requires Python 3.11+, uv, Node **22.12.0+** and npm. The control service and
desktop connection path are POSIX-portable (CI runs on Linux); only Keychain-backed
secret enrollment needs macOS. Platform acceptance is stated per check, not as a
universal OS claim. Python's SQLite must
provide built-in deterministic, innocuous `json_extract` for defensive recovery;
an incompatible build is rejected before control-state writes. See
[runtime prerequisites](CONTRIBUTING.md#setup). In a fresh state directory:

```sh
uv sync --locked --extra mcp
uv run --locked tessera init --state-dir .tessera
uv run --locked tessera serve --state-dir .tessera --port 8765
```

In another terminal:

```sh
npm ci --prefix desktop
npm start --prefix desktop
```

Connect to `http://127.0.0.1:8765` and select the private `.tessera/owner.header`
through the app's file picker; never paste its contents. Initialize only once;
existing state needs the documented backup/migration procedure (`tessera backup`,
`tessera migrate`, `tessera restore`; see the command index below). Backups are bounded
at 1 GiB unless the operator passes `--max-backup-bytes`
([recovery](docs/recovery.md)). `tessera deploy-check` reports what a deploy still needs
(pending migrations, the backup bound, config keys a release removed, provider profiles, stored
campaigns the new code cannot read, and each service's own startup validation run under the new
release with `--check-config`) and applies the safe fixes with a receipt ([deploy check](docs/deploy-check.md)); `tessera deploy-upgrade`
runs the whole upgrade (preflight, a lease-aware stop guard, capped backup, migrate, ordered restart, health, smoke, receipt) as
one dry-run-first command ([deploy upgrade](docs/deploy-upgrade.md)); `tessera deploy-request`
records a gated release that deploys itself once nothing blocks it ([deploy request](docs/deploy-request.md)). Follow the
[screen-by-screen quickstart](docs/quickstart.md) for review/export and troubleshooting.
Native installation and picker/save acceptance require their own checks;
simulator evidence does not close those gates.

### Command index

Console scripts installed by the package, one line each:

- `tessera`: `init`, `serve`, `migrate`, `backup`, `restore`, `retention`, `campaign`, `workspace`,
  `admin` (including `provider-trust`), `agent-proposal`, `agent-sandbox`,
  `connection-tunnel`, plus lab setup commands (`minikube-provision`, `astra-*`).
  Also: `status` (campaigns, cloud slots, spend and stuck items in plain words), `agent`
  ([hosted agents](docs/hosted-agents.md)), `agent-run` (local loop runs, fake provider only),
  `data` ([research data](docs/research-data.md)), `modules`, `experiments` and `ledger` (the owner's
  research decisions and reads), `authority`, `providers`, `credentials`, `reasoning`,
  `salad-trueup`, `storage`, `db`, `deploy-check`, `deploy-upgrade`, `deploy-request`,
  `deploy-rollback`, `mcp manifest` and `dev`. Installing a Trading plugin package
  (historical data or security master) adds `trading`.
  `tessera retention plan|apply|verify` prunes old backups and unreferenced artifacts by an
  operator policy: a dry run first, never the last restorable backup or anything a live
  campaign, lineage or hold references, every deletion on a receipt ([ADR 0094](docs/decisions/0094-storage-retention-policy.md), [recovery](docs/recovery.md)).
  `tessera serve` also takes scheduled control database backups when the retention policy sets `scheduled_backup: true` (opt-in), keeps at least two restorable ones when it prunes, and reports disk space in health ([ADR 0285](docs/decisions/0285-scheduled-backup-retention-disk-guard.md)). A timer pass takes no backup while the newest verified one (a deploy's included) is under `scheduled_backup_recent_hours` (default 6) old ([ADR 0313](docs/decisions/0313-recent-backup-suppresses-scheduled-and-executor-profiles-freshness.md)).
  `tessera storage place-stage-outputs` copies succeeded stage outputs to the operator's
  `artifact_large` bucket profile (for example a private Cloudflare R2 bucket) and reads each copy
  back hashed; licensed outputs stay local, and without that placement nothing leaves the machine.
  `tessera storage placement-run` is the same as one bounded, locked run with a receipt, for a timer
  ([platform storage](docs/platform-storage.md#scheduled-stage-output-placement)).
  `tessera storage stage-outputs` shows each output's status and `tessera storage preflight` is an
  opt-in probe of one bucket profile ([ADR 0245](docs/decisions/0245-platform-storage.md)).
  `tessera db table-sizes` reports each table's rows and bytes from the stopped database, read-only
  ([ADR 0271](docs/decisions/0271-faster-retention-and-unrestorable-removal.md)).
  `tessera db compact` reclaims free space in the control database while the service is
  stopped, keeping the previous database as a restorable backup ([recovery](docs/recovery.md)).
  `tessera deploy-check` reports what a deploy still needs and applies the safe fixes with a receipt
  ([deploy check](docs/deploy-check.md)); `tessera deploy-upgrade` runs the whole upgrade as one
  dry-run-first command ([deploy upgrade](docs/deploy-upgrade.md)); `tessera deploy-request` records a
  gated release that deploys itself once nothing blocks it ([deploy request](docs/deploy-request.md)).
- `tessera-worker` / `tessera-worker-daemon`: worker CLI (`development-poll`) and its
  supervised daemon.
  A stage watcher (on by default in the worker and in the Salad executor, [ADR 0125](docs/decisions/0125-stage-watcher-on-by-default.md): the kill-switch marker `<workspace>/stage-watch.kill` is only named, never created by the platform, and while it exists the watcher files no decision requests and makes no model calls while observing and reporting continue; opt out in the worker with `--no-stage-watcher` (worker only) or in the Salad executor with `"stage_watcher": {"enabled": false}` (the executor has no flag; it logs one bounded line instead), and an unusable default directory means no watcher and one stderr line, never a refused stage) observes and reports and never acts: it cannot stop, cancel, retry, resize or re-route anything. It may also file closed retry and resize *requests* (no shipped caller files them yet) that control records as advisory events and nobody admits ([ADR 0111](docs/decisions/0111-stage-watcher-decision-requests-and-remote-wiring.md)). It is described in [docs/stage-watcher.md](docs/stage-watcher.md), which also covers the Salad executor option.
- `tessera-mcp`: MCP server for agent clients.
- `tessera-salad-operator` / `tessera-salad-cleanup`: human-only Salad setup and cleanup.
- `tessera-salad-executor` / `tessera-salad-guardian`: supervised Salad campaign executor and spend guardian (units in `deploy/systemd/`, launchd templates in `deploy/launchd/`).
- `tessera-garage-operator`: fixed-target stdio operator for one self-hosted control host
  (`TESSERA_GARAGE_HOST` and `TESSERA_GARAGE_USER` name the host and user; "garage" is only the
  fixed name of this profile, described in `deploy/garage-control/`).
- `tessera-k8s-operator`: fixed-target operator for a local Docker Desktop control namespace (admission, backup, activation; some tools write).
- `tessera-reasoning`: manually started, admission-gated reasoning runtime (default: the Anthropic
  Messages API called directly with an API key held only as a systemd credential reference;
  optional: OpenAI included ChatGPT OAuth through the OpenCode V2 harness,
  [ADR 0082](docs/decisions/0082-agent-loop-anthropic-destination.md)).
- `tessera-a2a-peer`: [A2A peer](docs/a2a-peer.md) (frozen; needs the `a2a` extra).
- `tessera-reasoning-readiness`: read-only check that everything a first receipted reasoning call
  needs is in place except the key value ([first-call readiness](docs/first-call-readiness.md),
  [ADR 0109](docs/decisions/0109-reasoning-first-call-readiness.md)).
- `tessera-review`: `submit` requests an advisory code review job for a branch of an
  operator-mapped repository (ADR 0108 (proposed): [decision](docs/decisions/0108-code-review-submit.md),
  [review jobs](docs/mcp-review-jobs.md)).
- `tessera-submit-runner`: optional scheduled runner that turns approved, pending submission records
  into campaigns; it never approves or widens anything
  ([ADR 0143](docs/decisions/0143-agent-loop-submits-owner-approved-campaigns.md)).
- `tessera-stuck-loop`: optional runner that offers stuck-campaign findings to a standing loop; a
  person still acts ([stuck campaigns](docs/campaign-stuck.md)).
- `tessera-service-credential`: installs a service credential (such as a model API key) from standard
  input as root-owned systemd credential files with a receipt that holds only a reference and a
  fingerprint ([service credentials](docs/service-credentials.md),
  [ADR 0093](docs/decisions/0093-service-credential-install.md)).

## Architecture

**Desktop → control plane → execution plane.** The desktop is a client; the control
service owns revisions, authorization and durable records; workers perform
explicitly admitted execution. One documented exception: with the opt-in
`--agent-sandbox-config`, `serve` itself calls the Kubernetes API for Agent Sandbox
(a frozen plane, ADR 0033; it holds cluster credentials, and moving those calls into a
worker is not done). Approvals, artifact custody, cost settlement and
scientific acceptance are separate decisions. External trackers are not authority.

See the [documentation guide](docs/README.md) for user, operator and developer
navigation, [capabilities and limits](docs/implemented-capabilities.md) for current
status, and [DESIGN.md](DESIGN.md) for authoritative contracts.

## Limits and safety

- Several planes (Salad guardian stack, capability broker, Kubernetes/minikube
  plumbing, Astra, A2A peer) are frozen to bug and security fixes by
  [ADR 0033](docs/decisions/0033-freeze-over-built-planes.md) and are lab code, not
  maintained product surfaces. The agent and reasoning plane (research journey, reasoning
  supervisor, OpenCode harness binding) is unfrozen by
  [ADR 0082](docs/decisions/0082-agent-loop-anthropic-destination.md).
- The reasoning runtime reaches a model only through an enrolled destination: the Anthropic
  Messages API by API-key reference (the default and only Anthropic mode;
  Tessera's own client), or optionally OpenAI included ChatGPT OAuth. It refuses to start when
  `ANTHROPIC_API_KEY` is set; the key is a systemd credential only. The Anthropic host is on the
  model-runtime allowlist and Tessera's transport enforces it (https only, exact host and port,
  environment proxies ignored, redirects refused); host firewalling remains recommended defence
  in depth, and no sandbox or campaign-stage egress is added. Before each billed call, per-call
  input, output and cost caps, daily token and cost caps and the grant budget are checked, and
  every model call has an append-only receipt with computed cost and output hash
  ([ADR 0083](docs/decisions/0083-model-call-receipts.md)); rate limits back off with the same
  model, never a downshift. Tool use is deny by default: an operator may allow exact Tessera MCP
  tools (same agent token and control-plane scope checks), pinned by a tool-catalog digest and
  bounded by `max_steps`, a tool-call cap and a result-size cap; each turn and tool call is
  receipted by digest only, caps count across turns, and the kill switch is checked before each
  turn and each tool call. Every requested tool call has one row whose status is the whole
  model: an intent row (`started`) before it runs, completed once to `succeeded`, `error` or
  `uncertain` (never retried; the run halts), or `denied`, or `refused` with a fence code or
  `turn_limit_reached` for tools requested on the last turn. A loop paused by a rate limit is
  durable across restarts (private pending file, digest journalled and verified before
  resuming), and each tool-using turn adds one bounded aggregated provenance record once its
  rows are terminal. The OpenAI/OpenCode path runs tools in its harness without per-tool digest receipts.
  For OpenAI the pinned harness connects and no network-level enforcement for it is implemented. No reasoning run is claimed
  until an operator admits one.
- Model spend is a budget of its own, separate from compute, Salad and grant budgets
  ([ADR 0090](docs/decisions/0090-model-spend-ledger.md), [operator page](docs/model-spend.md)):
  a person sets per-call and UTC-daily limits per project and model destination; the supervisor
  reserves each call's worst case in the control plane before it is made and settles the computed
  cost afterwards. A call over a limit, or with no limit configured or the ledger unreachable, is
  refused before anything is sent (fail closed), and the model is never silently changed to a cheaper
  one. A refusal is evaluated again once a person raises a limit or the UTC day rolls over. A call
  that names the agent authority grant paying for it also spends that grant's budget: the
  reservation is refused when the grant is revoked or has less left than the worst case, and the
  grant's remaining budget is derived from the ledger, so sequential runs cannot bill past it
  ([ADR 0142](docs/decisions/0142-grant-budget-debited-by-model-spend.md)). The agent loop needs no
  running experiment to make a call: a person (or the owner) issues a
  reasoning-only grant that authorizes model calls alone, with its own budget and expiry, requires a
  configured spend limit, and can neither consume, delegate nor affect any execution
  ([ADR 0155](docs/decisions/0155-reasoning-only-grant.md)); the egress to the model host is limited by
  the model destination and the egress allowlist, not by the grant. Only
  billed destinations use the ledger. Totals are readable through `tessera_model_spend`, every
  settlement is on the call's receipt, and a person resolves an open (uncertain) reservation through a
  recorded route. `tessera-reasoning-readiness` checks everything a first receipted call needs except the
  key value, read-only ([ADR 0109](docs/decisions/0109-reasoning-first-call-readiness.md)). Cost is computed from operator-pinned prices (an estimate, not an invoice); no live model
  call has been made to verify this.
- Single runs outside campaigns have no automatic retry or scheduling; a failed or
  unknown run is reconciled by a person.
- Provider activation is disabled by default; no hosted service or production
  organization authentication is promised.
- Native OS dialogs, independent-host operation, live Sandbox isolation, integrated
  model reasoning, cost settlement and scientific validity need separate evidence.
- Results can be late, quarantined or unclassified even after authorized retrieval.
  Successful execution is not a scientific finding or publication approval.
- This source alpha is not a signed binary release. See the
  [release checklist](docs/release-checklist.md) for remaining gates.

## Contributing and security

Use [CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests and bounded live fixtures.
Read [SECURITY.md](SECURITY.md) before reporting vulnerabilities: do not post secrets,
research data or exploit details publicly; GitHub private vulnerability reporting
is enabled through the repository's Security page. Tessera source is [MIT licensed](LICENSE); bundled
third-party runtimes retain their own license notices.
