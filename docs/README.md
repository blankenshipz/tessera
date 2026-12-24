# Tessera documentation

Tessera helps computational researchers keep a durable account of a question,
bounded experiment, evidence and human decision. It is a developer alpha for local
evaluation. Hosted agents and model reasoning are available as opt-in components, but
an integrated agent-run investigation has not been demonstrated. For a map of the services,
read the [architecture overview](architecture.md). Otherwise start with the reader paths below; protocol specifications and opt-in fixture runbooks are
references, not claims of a supported production deployment.

## Plan, run, monitor, review and revisit research

- **Start and plan:** [Quickstart](quickstart.md) for local setup and versioned
  designs; [tabular starter](tabular-starter.md) for a concrete synthetic-data
  question, baseline, intervention and comparison criteria.
- **Use a browser or phone:** [Web interface](web-interface.md) for the workspace in a desktop or
  mobile browser; [mobile app](mobile-app.md) for the native iOS and Android client.
- **Run a bounded attempt:** [Local API workflow](local-api-workflow.md) (failures:
  [control API error responses](control-api-errors.md)) for the
  separate operator handoff, approval, grant, admission and execution. Recording
  a plan in the desktop does not start a job.
- **Run a staged campaign:** [Campaigns](campaigns.md) for a submitted spec, one human
  approval and the platform runner, with
  [command-line verbs](campaigns.md#command-line-results-waves-and-steering) for results, waves
  and steering; Salad GPU stages are refused unless the operator supplies Salad profiles.
- **Supervise an agent:** [Supervised loop](supervised-loop.md) for propose, approve,
  run, observe and critique with one local owner and one MCP-enrolled agent.
- **Let Tessera run an agent:** [Hosted agents](hosted-agents.md) for always-on agents with caps, and
  a comparison of the different kinds of agent.
- **Monitor and stop:** [Execution monitor](execution-monitor.md) (an opt-in,
  operator-enrolled mTLS listener inside the control service; off by default) and
  [desktop execution procedure](../desktop/EXECUTION.md) for attempt/output
  inspection and stop boundaries; requested cancellation is not confirmed termination.
- **Review and decide:** [Research records](research-human-records.md) for linked
  measurements, conclusions and corrections; the quickstart separates quarantine
  retention, retrieval release and export from scientific acceptance.
- **Revisit the investigation:** reconnect to durable records without replaying
  commands; use [dataset snapshots](dataset-snapshots.md) and
  [workspace adoption](workspace-adoption.md) to retain provenance without
  mistaking metadata for transferred or validated data.
- **Check the boundary:** [Capabilities and limits](implemented-capabilities.md)
  separates implemented components, demonstrated journeys and planned capabilities.

## Install and upgrade

- [Installation](installation.md): Python distribution, desktop and separate services.
- [CLI reference](cli-reference.md): everyday `tessera` commands, output and exit codes, and how to
  recover from common errors.
- [Operator setup](runtime-operator-setup.md): private state, upgrades and enrollment.
- [Administrator setup](admin-setup.md): the administrative workspace and its security runbook;
  [administration API errors](admin-api-errors.md) lists what each refusal means and what to do.
- [Upgrading to v0.153.0](operations/upgrade-to-0.153.md): what to check first, and what changes.
- [Deploy check](deploy-check.md): one report of what a deploy still needs, with receipted fixes.
- [Deploy upgrade](deploy-upgrade.md): the checked upgrade command, dry-run first, with a deploy receipt.
- [Deploy request](deploy-request.md): a gated release that deploys itself once nothing blocks it.
- [Enablement runbook](operations/enablement-runbook.md): what to switch on after a deploy, with a
  check that each feature is in use.
- [Service health and alerts](operations/health-and-alerts.md): service health probes, `tessera status`
  liveness alerts, and alert delivery, which is off by default.
- [Compatibility](compatibility-matrix.md): runtime requirements and protocol pins.
- Service files: [systemd units](../deploy/systemd/README.md),
  [agent platform](../deploy/remote-agent-platform/README.md), [worker](../deploy/worker/README.md)
  and [executor renewal](../deploy/executor/README.md). The source tree also has a self-hosted
  control profile in `deploy/garage-control/`.
- [Worker deployment](worker-deployment.md) and [worker lifecycle](worker-lifecycle.md): run the
  development worker unattended, and enroll, renew or replace it.
- [Setting up a GPU host for docker-gpu-v1](operations/gpu-host-setup.md): operator runbook and live
  proof procedure; unit-tested, not yet proven on a real host.
- [People enrollment](people-enrollment.md): enrolling a person as a separate human enrolment root.
- [Service credentials](service-credentials.md): installing a service credential (such as a model
  API key) as a systemd credential reference.
- [Credential health](credential-health.md) and
  [re-enrolling an expired credential](operations/credential-reenrollment.md): reported expiry
  of provider credentials (metadata only), refused work, and the supported rotation.
- [Privacy](privacy.md), [support](support.md) and [security reporting](../SECURITY.md).

## Backup and recovery

- [Backup and recovery](recovery.md): backups, permanently held restores, compaction, the WAL switch,
  [retention](recovery.md#retention-of-backups-and-unreferenced-artifacts) and
  [scheduled backups](recovery.md#scheduled-backups-retention-and-disk-guard).
- [Database maintenance recovery](db-maintenance-recovery.md): what to expect after an interrupted
  `tessera db compact`, `tessera db trim-idempotency` or `tessera restore`.
- [Local control upgrade](local-control-upgrade.md): a bounded local upgrade procedure (candidate
  implementation).

## Storage

- [Project artifacts](project-artifact-storage.md) and [quarantine](artifact-quarantine.md): custody
  and release of outputs.
- [Large artifacts](large-artifacts.md): chunked, bounded-memory handling of multi-gigabyte outputs.
- [Artifact lineage](artifact-lineage.md): which output came from which input.
- [Platform storage](platform-storage.md): remote objects by reference, S3-compatible bucket
  profiles, backup by reference and licensed-input admission.
- [Research data storage providers](storage-providers.md): where dated rows, raw custody
  and cuts live (built-in local files, optional Cloudflare R2 plugin, `packages/tessera-storage-cloudflare-r2`).

## Campaign operations

- [Campaigns](campaigns.md): specs, approval, the runner, receipts, budgets and gates.
- [Campaign providers](campaign-providers.md): the provider file, the self-hosted provider,
  the Salad provider and the service loop contract.
- [Provider trust](provider-trust.md): per-provider data-class setting for
  campaign stages (ADR 0040).
- [Licence labels](license-labels.md): which providers may receive labelled inputs.
- [Input delivery](input-delivery.md): how a worker receives its authorized inputs.
- [Sandbox egress](sandbox-egress.md): network access of a stage.
- [Compute vendors](compute-vendors.md): the vendor adapter contract for rented GPU
  capacity (RunPod, Vast.ai, Modal, Lambda Cloud), spend caps and receipts; campaigns
  can use RunPod only, through an optional provider with no live run recorded yet.
- [Image build stages](image-build.md): the builder image recipe, operator setup and lineage into later stages.
- [Stage entrypoint tests](stage-entrypoint-tests.md): test an entrypoint before a paid run.
- [Stage watcher](stage-watcher.md): the execution-plane agent that observes one attempt and reports.
- [Stuck campaigns](campaign-stuck.md): how a stalled campaign is found and what to do.
- [Platform validation](platform-validation.md): checking the platform end to end.

## Salad

- [Salad operator setup](salad-operator-setup.md): one-time account, project and profile setup.
- [Salad proxy](salad-proxy.md): the Salad server proxy milestone and activation runbook.
- [Guardian and custody](salad-safety-service.md): the independent service that bounds and stops runs.
- [Spend safety](salad-spend-safety.md): how Salad spending is limited.
- [More than four routes at once](operations/salad-width.md): requirements, steps and rollback.

## Agents

- **Overview:** [Hosted agents](hosted-agents.md) compares the kinds of agent and explains the ones
  Tessera runs. [Agent loop evals](agent-loop-evals.md) shows how the loop is tested.
- **Pause, stop or question a run:** [Agent loop troubleshooting](agent-loop-troubleshooting.md) covers
  the loop control routes, their refusal codes and what to do about each.
- **Your own MCP client:** [API and MCP quickstart](api-mcp-quickstart.md) (setup, checks and
  troubleshooting), [governed agent setup](remote-agent-platform-install.md),
  [client contract](mcp-client-contract.md), [campaign client path](mcp-campaign-client-path.md),
  [steering a campaign](mcp-steering.md), its [gap list](mcp-steering-gaps.md),
  [research and review jobs](mcp-review-jobs.md), the [full workflow](mcp-full-workflow.md) and the
  [harness observer](mcp-harness-observer.md).
- **Approval without waiting for a person:** [Delegated approver](delegated-approver.md),
  including the `tessera delegations` commands.
- **Model reasoning:** [reasoning runtime](remote-reasoning-runtime.md),
  [first-call readiness](first-call-readiness.md), [first-call operations](reasoning-first-call-ops.md)
  and the [model spend budget](model-spend.md).
- **Other agent systems:** [A2A peer](a2a-peer.md), its
  [public output transport](a2a-generated-output.md) and
  [off-platform agents working with hosted agents](offplatform-agent-interop.md).
- **Identity and preparation:** [runtime setup](runtime-setup.md) (identity, policy, financial
  references and revocation) and [bounded autonomy](bounded-autonomy.md) (preparation plans; no model).

## Research data and Trading

- [Research data](research-data.md): connectors, ingests, cuts and what to do when one fails.
  The connector and Trading packages each have a README under `packages/` in the source tree.
- [Trading module v1](trading-module-v1.md): the optional research-and-backtest module.
- [A standalone Trading instance](trading-standalone-instance.md): core plus Trading with no Salad provider.
- [Trading operator guide](trading-operator-guide.md): read-only status, doctor and readiness checks for dry-run/paper research.
- [Trading strategy runbook](trading-strategy-runbook.md): running, checking and scoring the reference ridge strategy on a data cut.
- [Trading fold inputs](trading-fold-inputs.md): event-bounded test inputs for its folds.
- [Trading security master](trading-security-master.md): security identities and lifecycles.
- [Trading read surfaces](trading-read-surfaces.md): reading gate, plan and vendor-archive state.

## Lab and frozen planes

These are lab code or references for a fixture, not supported deployments
([ADR 0033](decisions/0033-freeze-over-built-planes.md)).

- [Kubernetes deployment](../deploy/kubernetes/README.md),
  [Kubernetes lab control plane](kubernetes-lab-control-plane.md),
  [local Kubernetes operator](local-kubernetes-operator.md),
  [lab operations](single-active-lab-operations.md) and [connection tunnel](connection-tunnel.md):
  operator-owned targets; no automatic infrastructure authorization.
- [Docker Desktop Kubernetes check](docker-desktop-kubernetes-e2e.md),
  [Minikube setup](minikube-provisioning.md),
  [Minikube output fixture](minikube-persistent-output-fixture.md) and
  [remote reconnect check](remote-kubernetes-oauth-reconnect-e2e.md).
- [Astra operator setup](astra-operator-setup.md) and
  [offline installation plans](astra-installation-offline.md).
- [Agent Sandbox](agent-sandbox.md): direct one-shot adapter and live prerequisites.
- Ordinary Docker service: [control contract](ordinary-docker-control.md),
  [execution](ordinary-docker-execution.md), [worker service](ordinary-docker-worker-service.md) and
  [HTTP binding](ordinary-docker-http-binding.md).
- [Execution targets](execution-targets.md), [external-operation journal](external-operation-journal.md)
  and [abandoned local routes](local-route-recovery.md).

## Develop and verify

- [Contributing](../CONTRIBUTING.md): setup, default checks and opt-in fixtures.
- [Design](../DESIGN.md): authoritative product, authority and safety contracts.
- [Research statistics](research-stats.md): planned tests, stop monitors, rollback detectors, proper scores, PIT and calibration, and deflated Sharpe, as a stdlib-only library with no campaign wiring.
- [Control API and MCP quickstart](api-mcp-quickstart.md): call the API with `curl`, connect an MCP
  client, run the smoke checks and troubleshoot; then [error responses](control-api-errors.md).
- [Records API](records-api.md), [agent authority](agent-authority-interface.md),
  [provenance](agent-provenance-interface.md) and [runtime bindings](runtime-bindings-interface.md).
- [Gate evidence](gate-evidence.md): split locks, leakage audits, per-seed metrics,
  replicate aggregates, bound (version-2) gates and research-program spend.
- [Admission](execution-admission.md), [capability policy](agent-capability-policy.md),
  [runtime admission v2](runtime-admission-v2.md) and [guard evidence](guard-phase-evidence.md).
- [Release checklist](release-checklist.md), [packaging](release-candidate.md),
  [source gates](release-candidate-gates.md) and [protocol checks](protocol-compatibility.md).
- [Dependencies](dependencies.md): where each dependency comes from, and its licence.
- [Architecture decisions](decisions/): numbered records (`NNNN-title.md`) of why something was
  built as it is. A later record can amend an earlier one, so check its status first. The first is
  [ADR 0001](decisions/0001-control-plane-foundation.md).

Other pages in this directory are focused interface or fixture references. Dated
implementation journals, candidate reports and obsolete reviews are retained in
Git history rather than duplicated in the current guide. Private receipts and
runtime state are not public documentation.
