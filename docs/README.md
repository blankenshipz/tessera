# Tessera documentation

Tessera helps computational researchers keep a durable account of a question,
bounded experiment, evidence and human decision. It is a developer alpha for local
evaluation, not yet an integrated agent-assisted research workflow. Start with the
reader paths below; protocol specifications and opt-in fixture runbooks are
references, not claims of a supported production deployment.

## Plan, run, monitor, review and revisit research

- **Start and plan:** [Quickstart](quickstart.md) for local setup and versioned
  designs; [tabular starter](tabular-starter.md) for a concrete synthetic-data
  question, baseline, intervention and comparison criteria.
- **Run a bounded attempt:** [Local API workflow](local-api-workflow.md) for the
  separate operator handoff, approval, grant, admission and execution. Recording
  a plan in the desktop does not start a job.
- **Run a staged campaign:** [Campaigns](campaigns.md) for a submitted spec, one human
  approval and the platform runner; Salad GPU stages are refused unless the operator
  supplies Salad profiles.
- **Supervise an agent:** [Supervised loop](supervised-loop.md) for propose, approve,
  run, observe and critique with one local owner and one MCP-enrolled agent.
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

## Operate a service

- [Installation](installation.md): Python distribution, desktop and separate services.
- [Operator setup](runtime-operator-setup.md): private state, upgrades and enrollment.
- [Storage](project-artifact-storage.md), [quarantine](artifact-quarantine.md) and
  [backup/recovery](recovery.md): custody, retention and permanently held restores.
- [Research data storage providers](storage-providers.md): where dated rows, raw custody
  and cuts live (built-in local files, optional Cloudflare R2 plugin).
- [Platform storage](platform-storage.md): remote objects by reference, S3-compatible bucket
  profiles, backup by reference and licensed-input admission.
- [Worker deployment](worker-deployment.md): run the development worker unattended
  under a supervisor, systemd or launchd.
- [Runtime setup](runtime-setup.md) and [governed agents](remote-agent-platform-install.md):
  explicit identity, policy, financial references and revocation.
- [Provider trust](provider-trust.md): per-provider data-class setting for
  campaign stages (ADR 0040).
- [Credential health](credential-health.md) and
  [re-enrolling an expired credential](operations/credential-reenrollment.md): reported expiry
  of provider credentials (metadata only), refused work, and the supported rotation.
- [Service credentials](service-credentials.md): installing a service credential (such as a model
  API key) as a systemd credential reference.
- [Model spend](model-spend.md): the operator budget for the reasoning runtime's model calls.
- [People enrollment](people-enrollment.md): enrolling a person as a separate human enrolment root.
- [Large artifacts](large-artifacts.md): chunked, bounded-memory handling of multi-gigabyte outputs.
- [Stage watcher](stage-watcher.md): the execution-plane agent that observes one attempt and reports.
- [Salad proxy](salad-proxy.md): the Salad server proxy milestone and activation runbook.
- [Deploy check](deploy-check.md): one report of what a deploy still needs, with receipted fixes.
- [Deploy upgrade](deploy-upgrade.md): the checked upgrade command, dry-run first, with a deploy receipt.
- [Deploy request](deploy-request.md): a gated release that deploys itself once nothing blocks it.
- [Enablement runbook](operations/enablement-runbook.md): what to switch on after a deploy, with a check that each feature is in use.
- [Campaign providers](campaign-providers.md): the provider file, the self-hosted provider,
  the Salad provider and the service loop contract.
- [Trading module v1](trading-module-v1.md), [Trading fold inputs](trading-fold-inputs.md) and
  [a standalone Trading instance](trading-standalone-instance.md): the optional research-and-backtest
  module, event-bounded test inputs for its folds, and a core-plus-Trading instance with no Salad
  provider.
- [Image build stages](image-build.md): the builder image recipe, operator setup and lineage into later stages.
- [Agent Sandbox](agent-sandbox.md): direct one-shot adapter and live prerequisites.
- [Kubernetes deployment](../deploy/kubernetes/README.md),
  [Astra operator setup](astra-operator-setup.md) and [connection tunnel](connection-tunnel.md):
  operator-owned targets; no automatic infrastructure authorization.
- [Privacy](privacy.md), [support](support.md) and [security reporting](../SECURITY.md).

## Develop and verify

- [Contributing](../CONTRIBUTING.md): setup, default checks and opt-in fixtures.
- [Design](../DESIGN.md): authoritative product, authority and safety contracts.
- [Research statistics](research-stats.md): planned tests, stop monitors, rollback detectors, proper scores, PIT and calibration, and deflated Sharpe, as a stdlib-only library with no campaign wiring.
- [Compatibility](compatibility-matrix.md): runtime requirements and protocol pins.
- [Records API](records-api.md), [agent authority](agent-authority-interface.md),
  [provenance](agent-provenance-interface.md), [MCP workflow](mcp-full-workflow.md),
  [A2A peer](a2a-peer.md) and [runtime bindings](runtime-bindings-interface.md).
- [Campaign client path](mcp-campaign-client-path.md), [steering a campaign over MCP](mcp-steering.md)
  and [research and review jobs over MCP](mcp-review-jobs.md): directing campaigns and requesting
  advisory review jobs through `tessera_mcp`.
- [Gate evidence](gate-evidence.md): split locks, leakage audits, per-seed metrics,
  replicate aggregates, bound (version-2) gates and research-program spend.
- [Admission](execution-admission.md), [capability policy](agent-capability-policy.md),
  [runtime admission v2](runtime-admission-v2.md) and [guard evidence](guard-phase-evidence.md).
- [Release checklist](release-checklist.md), [packaging](release-candidate.md),
  [source gates](release-candidate-gates.md) and [protocol checks](protocol-compatibility.md).
- [Architecture decisions](decisions/0001-control-plane-foundation.md): numbered
  decisions in `decisions/` preserve implementation rationale.

Other pages in this directory are focused interface or fixture references. Dated
implementation journals, candidate reports and obsolete reviews are retained in
Git history rather than duplicated in the current guide. Private receipts and
runtime state are not public documentation.
