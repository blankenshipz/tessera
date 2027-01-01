# Tessera documentation

Tessera helps computational researchers keep a durable account of a question, a bounded experiment, its
evidence and the human decision. It is a self-hosted developer alpha. Hosted agents can propose and
submit work within caps, and approved campaigns run on the platform. Hosted agents are tested with
scripted or fake models, so no live agent research result is claimed. Read
[capabilities and limits](implemented-capabilities.md) for what is and is not established.

## Start here

**New to Tessera?** Follow [the first five minutes](quickstart.md#your-first-five-minutes): start the
control service, sign in from a browser, create a project and open your inbox. You need Python 3.11+ and
uv, and no cloud account or model key.

**Then follow a walkthrough:**

- [Your first autonomous agent with Owner Inbox guardrails in 10 minutes](first-agent-with-owner-inbox.md): tool and spend limits, a
  question in your inbox, your answer, memory, and a clean stop. It uses a script, not a model.
- [Connecting an external MCP tool safely with scoped grants](connect-external-mcp-tool.md): register, inspect, admit and restrict
  a third-party server. Agents can use only one that needs no credential; the page also shows scoped access that works today.

Or pick one:

1. [Record your first experiment design](quickstart.md#everyday-use-plan-monitor-review-and-revisit).
2. [Run a campaign](campaigns.md) after one approval.
3. [Decide how much may happen without you](involvement-levels.md), and use the
   [owner inbox](owner-inbox.md).
4. [Reach Tessera from your phone](use-cases/mobile-and-remote-operations.md) without a public port.
5. [Connect your own agent](api-mcp-quickstart.md) or [host one](agent-onboarding.md).

### Newest capabilities

| Capability | Read | Know this first |
|---|---|---|
| Owner inbox and involvement levels on Desktop, Remote Web and Mobile | [Involvement levels](involvement-levels.md), [owner inbox](owner-inbox.md) | A level grants nothing without a signed delegation. Hosted runs are told the level that applies to them, but their start-up brief still shows `hands_on` |
| Third-party MCP connector hub, denied by default | [Hub guide](mcp-connector-hub.md), [screens](mcp-connectors-ui.md) | Agents can use only servers that need no credential, and only when you turn it on |
| Remote Web over Tailscale, and the mobile app | [Web interface](web-interface.md#reach-it-from-a-phone), [mobile app](mobile-app.md) | No push notifications; the mobile app is built from source |
| Agent memory, context search and handoffs | [Agent memory](agent-memory.md) | Memory is untrusted data, never evidence or authority |
| Paper-only Trading workflow | [Trading module](trading-module-v1.md), [operator guide](trading-operator-guide.md), [paper execution](trading-paper-execution.md) | `live` is always refused; no approval or setting enables it |

## Find a guide

| I want to | Go to |
|---|---|
| Try Tessera on my computer | [The first five minutes](quickstart.md#your-first-five-minutes), then [getting started](#getting-started) |
| Decide what waits for me, or change how much I decide | [Owner inbox](owner-inbox.md), [involvement levels](involvement-levels.md) |
| Use Tessera from my phone | [Mobile and remote operations](use-cases/mobile-and-remote-operations.md) |
| See an end-to-end workflow for my field | [Use cases](#use-cases): [research agents](use-cases/autonomous-research-agents.md), [trading research](use-cases/quantitative-trading-research.md), [physical AI, materials and simulation](use-cases/physical-ai-materials-and-simulation.md), [robotics and world simulation](use-cases/robotics-world-simulation.md), [mobile and remote operations](use-cases/mobile-and-remote-operations.md), [MCP and API integration](use-cases/mcp-and-api-integration.md) |
| Pick a desktop, browser, phone or terminal client | [Clients](#clients) |
| Run and steer staged work | [Campaigns](#campaign-operations) |
| Work with agents | [Agents](#agents) |
| Call the API or MCP tools | [API, MCP and CLI](#api-mcp-and-cli) |
| Use dated data or the Trading module | [Research data and Trading](#research-data-and-trading) |
| Deploy, upgrade, back up | [Install and upgrade](#install-and-upgrade), [backup and recovery](#backup-and-recovery) |
| Fix an error | [Troubleshooting](#troubleshooting) |
| Build a module for my own field | [Write a module package](research-modules.md#write-a-module-package) |
| Contribute | [Develop and verify](#develop-and-verify) |

## Use cases

Each guide follows one scenario from setup to decision: who it is for, the steps, what is recorded,
what you decide, and the limits.

- [Autonomous research agents](use-cases/autonomous-research-agents.md): reproducible campaigns with
  hosted agents, tool allowlists, spend caps, and you as the point of escalation.
- [Quantitative trading research](use-cases/quantitative-trading-research.md): point-in-time data, name
  descriptors, SEC filing events, resampled replay, LightGBM diagnostics and repeatable paper days.
  Research, backtest and paper only.
- [Physical AI, materials and simulation](use-cases/physical-ai-materials-and-simulation.md): materials,
  robotics and world-simulation workflows with multi-fidelity cascades, adaptive series and compute
  profiles. It says which parts are connected to the control service and which are Python libraries.
- [Robotics and world simulation cookbook](use-cases/robotics-world-simulation.md): scene and split checks, a
  campaign around your own simulator, and a paired policy comparison. Tessera runs no simulator itself.
- [Mobile and remote operations](use-cases/mobile-and-remote-operations.md): one control service reached from
  desktop, browser and phone, a revocable credential for the phone, and approvals away from the desk.
- [MCP and API integration](use-cases/mcp-and-api-integration.md): a narrow credential for a coding agent or CI
  job, proposals that a person decides, and what to do after a refusal or a lost reply.

## Getting started

- [Quickstart](quickstart.md): start the service, open a client, record a design and review results.
- [Installation](installation.md): choose between desktop, browser, mobile and a self-hosted service.
- [Architecture overview](architecture.md): the services, their state and who may decide what.
- [Tabular starter](tabular-starter.md): a small synthetic-data question with a baseline, an
  intervention and comparison criteria.
- [Local API workflow](local-api-workflow.md): the separate approval, grant, admission and execution
  steps of one bounded run. Recording a plan in a client does not start a job.
- [Research records](research-human-records.md): measurements, conclusions and corrections.
- [Dataset snapshots](dataset-snapshots.md) and [workspace adoption](workspace-adoption.md): pin inputs
  and keep their provenance.
- [Capabilities and limits](implemented-capabilities.md): implemented components, demonstrated journeys
  and planned work.

## Clients

All clients use the same control service, permission checks and records.

- **Desktop:** [workspace guide](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md) and
  [execution procedure](../desktop/EXECUTION.md).
- **Web:** [web interface](web-interface.md) for use, [web app notes](https://github.com/blankenshipz/tessera/blob/main/web/README.md) for the page's
  behavior and checks, and [web service](https://github.com/blankenshipz/tessera/blob/main/deploy/web/README.md) for deployment.
- **Mobile:** [mobile app](mobile-app.md) for iOS and Android, [recovery and
  accessibility](mobile-recovery.md), and the [mobile source README](https://github.com/blankenshipz/tessera/blob/main/mobile/README.md).
- **Trading workspace:** [Trading in the desktop, web and mobile clients](trading-clients.md).
- **Command line:** [CLI reference](cli-reference.md).

## Install and upgrade

- [Installation](installation.md): Python distribution, desktop and separate services.
- [Local safeguards and production prerequisites](launch-readiness.md): what must be true before you rely
  on an installation.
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
  [agent platform](../deploy/remote-agent-platform/README.md), [worker](../deploy/worker/README.md),
  [executor renewal](../deploy/executor/README.md), [web interface](https://github.com/blankenshipz/tessera/blob/main/deploy/web/README.md) and
  [compute vendor watchdog](https://github.com/blankenshipz/tessera/blob/main/deploy/compute-vendors/README.md). There is also a
  [self-hosted control profile](https://github.com/blankenshipz/tessera/blob/main/deploy/garage-control/README.md).
- [Worker deployment](worker-deployment.md) and [worker lifecycle](worker-lifecycle.md): run the
  development worker unattended, and enroll, renew or replace it.
- [Setting up a GPU host for docker-gpu-v1](operations/gpu-host-setup.md): operator runbook and live
  proof procedure; unit-tested, not yet proven on a real host.
- [People enrollment](people-enrollment.md): enrolling a person as a separate human enrolment root.
- [Service credentials](service-credentials.md): installing a service credential (such as a model
  API key) as a systemd credential reference.
- [Secret custody](secret-custody.md): how connection tokens are sealed on the host, where the
  key-encryption key lives on each platform, and the owner commands to enroll, rotate and destroy.
- [Credential health](credential-health.md) and
  [re-enrolling an expired credential](operations/credential-reenrollment.md): reported expiry
  of provider credentials (metadata only), refused work, and the supported rotation.
- [Protected secret enrollment](protected-secret-enrollment.md): local macOS Keychain custody of secrets.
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
- [Scientific dataset bundles](scientific-dataset-bundles.md): typed multi-file datasets, validator
  binding and group-disjoint split locks (library contract; no API yet).
- [Artifact lineage](artifact-lineage.md): which output came from which input.
- [Platform storage](platform-storage.md): remote objects by reference, S3-compatible bucket
  profiles, backup by reference and licensed-input admission.
- [Research data storage providers](storage-providers.md): where dated rows, raw custody
  and cuts live (built-in local files, optional Cloudflare R2 plugin, `packages/tessera-storage-cloudflare-r2`).

## Campaign operations

- [Campaigns](campaigns.md): specs, approval, the runner, receipts, budgets and gates.
- [Campaign status](campaign-status.md): what state a campaign is in, why, and what to do next.
- [Command-line verbs](campaigns.md#command-line-results-waves-and-steering) for results, waves and
  steering.
- [Execution monitor](execution-monitor.md): an opt-in mTLS listener for attempts; off by default.
- [Campaign providers](campaign-providers.md): the provider file, the self-hosted provider,
  the Salad provider and the service loop contract.
- [Provider trust](provider-trust.md): per-provider data-class setting for
  campaign stages (ADR 0040).
- [Licence labels](license-labels.md): which providers may receive labelled inputs.
- [Input delivery](input-delivery.md): how a worker receives its authorized inputs.
- [Sandbox egress](sandbox-egress.md): network access of a stage.
- [Compute vendors](compute-vendors.md): the vendor adapter contract for rented GPU
  capacity (RunPod, Vast.ai, Modal, Lambda Cloud), spend caps and receipts. Campaigns can use
  RunPod only, through an [optional provider](campaign-providers.md#compute-vendor-provider-runpod-gpu)
  with no recorded live run.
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
  Tessera runs. [Set one up and verify it](agent-onboarding.md), then use the
  [agent commands](agent-cli.md) to talk to it. [Reliability of hosted agent runs](agent-reliability.md) covers retries, parked runs
  and wake delivery. [Agent loop evals](agent-loop-evals.md) shows how the loop is tested, and the
  [autonomous end-to-end checks](operations/autonomous-e2e.md) run it without a model.
- **Memory and context:** [Agent memory, context and tools](agent-memory.md) covers memory records,
  context search, the start-up brief, run handoffs, recovery when the context fills up and the
  tools for them.
- **Tools and refusals:** [tool access and refusals for hosted agents](agent-tools/tool-access-and-refusals.md).
- **Pause, stop or question a run:** [Agent loop troubleshooting](agent-loop-troubleshooting.md) covers
  the loop control routes, their refusal codes and what to do about each.
- **Owner escalation inbox and involvement level:** [Owner escalation inbox](owner-inbox.md) covers
  the unified escalation inbox, involvement levels, routes and CLI commands.
  [Involvement levels](involvement-levels.md) explains how much a project may decide without you, how to
  use both [in the desktop, web and mobile clients](involvement-levels.md#in-the-desktop-web-and-mobile-clients),
  what lowers a level, and what no level permits.
- **Your own MCP client:** [API and MCP quickstart](api-mcp-quickstart.md) (setup, checks and
  troubleshooting), the [supervised loop](supervised-loop.md) (propose, approve, run, observe, critique),
  [governed agent setup](remote-agent-platform-install.md),
  [client contract](mcp-client-contract.md), [campaign client path](mcp-campaign-client-path.md),
  [steering a campaign](mcp-steering.md), its [gap list](mcp-steering-gaps.md),
  [research and review jobs](mcp-review-jobs.md), the [full workflow](mcp-full-workflow.md) and the
  [harness observer](mcp-harness-observer.md).
- **Third-party tools for agents:** [MCP connectors](mcp-connectors.md): whose permissions a call uses,
  approvals, taint rules and the catalog. The [connector hub guide](mcp-connector-hub.md) has the
  commands, API routes, audit and incident steps, and the [operator guide](mcp-connectors-ui.md)
  covers the screens on desktop, web and mobile. You can register, test and review connectors; no
  agent run can use one yet.
- **Third-party MCP servers:** the [outbound MCP broker](mcp-broker.md), its systemd units, live check
  and refusal codes; the control plane uses it only to test connectors so far.
- **Approval without waiting for a person:** [Delegated approver](delegated-approver.md),
  including the `tessera delegations` commands.
- **Scientific work:** [scientific tools and agent roles](scientific-agent-roles.md), opt-in tool
  contracts and five pinned roles; no scientific handler ships with the platform.
- **Model reasoning:** [reasoning runtime](remote-reasoning-runtime.md),
  [first-call readiness](first-call-readiness.md), [first-call operations](reasoning-first-call-ops.md)
  and the [model spend budget](model-spend.md).
- **Other agent systems:** [A2A peer](a2a-peer.md), its
  [public output transport](a2a-generated-output.md) and
  [off-platform agents working with hosted agents](offplatform-agent-interop.md).
- **Identity and preparation:** [runtime setup](runtime-setup.md) (identity, policy, financial
  references and revocation) and [bounded autonomy](bounded-autonomy.md) (preparation plans; no model).

## API, MCP and CLI

- [API and MCP quickstart](api-mcp-quickstart.md): call the API with `curl`, connect an MCP client and run
  the smoke checks.
- [MCP client contract](mcp-client-contract.md): start-up, retries and refusal codes.
- [CLI reference](cli-reference.md): commands, output, exit codes and console scripts.
- Error contracts: [control API](control-api-errors.md), [research API](research-api-errors.md) and
  [administration API](admin-api-errors.md).
- [Records API](records-api.md): research records over HTTP.

## Research data and Trading

The Trading module is optional and covers research, backtest and paper simulation only. It has no live
order path.

- [Research data](research-data.md): connectors, ingests, cuts and what to do when one fails.
- Connector packages: [SEC EDGAR](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-connector-edgar/README.md),
  [FRED/ALFRED](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-connector-fred/README.md) and
  [Tiingo](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-connector-tiingo/README.md).
- [Research modules](research-modules.md): optional modules for a field, how to switch them on and off,
  their safety limits, and how a package adds one.
- [Trading module v1](trading-module-v1.md): the optional research-and-backtest module.
- [A standalone Trading instance](trading-standalone-instance.md): core plus Trading with no Salad provider.
- [Trading operator guide](trading-operator-guide.md): read-only status, doctor and readiness checks for dry-run/paper research.
- [Trading strategy runbook](trading-strategy-runbook.md): running, checking and scoring the reference ridge strategy, or forecasts made elsewhere, on a data cut, with optional book limits, envelope and risk guard.
- [Trading paper execution](trading-paper-execution.md): simulated orders, fills, risk limits and a verified ledger; sends no order.
- [Trading fold inputs](trading-fold-inputs.md): event-bounded test inputs for its folds.
- [Trading policy engine](trading-policy-engine.md): the multi-period planner, its fallbacks and a synthetic dry-run comparison.
- [Trading security master](trading-security-master.md): security identities and lifecycles.
- [Trading data decisions](trading-data-decisions.md): idempotency, single-flight build locking, crash reconciliation and restore-hold checks.
- [Trading read surfaces](trading-read-surfaces.md): reading gate, plan and vendor-archive state.
- [Trading API, MCP tools and commands](trading-api-and-mcp.md): the module summary, research views and dry-run preview.
- [Trading in the clients](trading-clients.md): the Trading workspace on desktop, web and mobile, its states and its limits.
- Trading package READMEs: [module](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading/README.md),
  [historical data](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-historicaldata/README.md),
  [security master](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-securitymaster/README.md),
  [panel](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-panel/README.md),
  [filing events](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-events/README.md),
  [forecast](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-forecast/README.md),
  [book](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-book/README.md),
  [tournament](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-tournament/README.md),
  [evaluation](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-evaluation/README.md),
  [stress](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-stress/README.md),
  [snapshot](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-snapshot/README.md),
  [replay](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-replay/README.md),
  [parity](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-parity/README.md),
  [diagnostics](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-diagnostics/README.md),
  [market state](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-marketstate/README.md),
  [descriptors](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-descriptors/README.md) and
  [market model](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-marketmodel/README.md), with its
  [PyTorch workload](https://github.com/blankenshipz/tessera/blob/main/workloads/trading-marketmodel/README.md).

- [Materials module](materials-module.md): optional materials research packages, off until enabled, with
  no simulator or instrument control.

## Troubleshooting

| Problem with | Read |
|---|---|
| First start, connecting, credentials | [Quickstart troubleshooting](quickstart.md#troubleshooting-and-limits) |
| A `tessera` command | [CLI troubleshooting table](cli-reference.md#troubleshooting) |
| The desktop, browser or phone client | [Desktop](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md#troubleshooting), [web](web-interface.md#troubleshooting), [mobile](mobile-app.md#troubleshooting) |
| A refused API request | [Control API](control-api-errors.md), [research API](research-api-errors.md), [administration API](admin-api-errors.md) |
| An MCP client | [MCP troubleshooting](mcp-troubleshooting.md) |
| Pausing, stopping or questioning an agent loop | [Agent loop troubleshooting](agent-loop-troubleshooting.md) |
| A delegation or the delegated approver | [Delegation troubleshooting](delegation-troubleshooting.md) |
| An agent Sandbox | [Sandbox troubleshooting](agent-sandbox-troubleshooting.md) |
| A campaign that does not move | [Campaign status](campaign-status.md), [stuck campaigns](campaign-stuck.md) |
| A deploy check that warns or fails | [Deploy check troubleshooting](deploy-check-troubleshooting.md) |
| A lost, old or interrupted database | [Backup and recovery](recovery.md), [database maintenance recovery](db-maintenance-recovery.md) |

## World Simulation

- [World Simulation module](worldsim-module.md): the optional packages for checking scenes, scoring
  simulated worlds and viewing the evidence read-only.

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

- [Contributing](../CONTRIBUTING.md): outside contributions are welcome, starting with an issue
  (pull requests are not accepted unless a maintainer asks for one); setup, default checks and
  opt-in fixtures. Issues and source are at <https://github.com/blankenshipz/tessera>.
- [Design](../DESIGN.md): authoritative product, authority and safety contracts.
- [Research statistics](research-stats.md): planned tests, stop monitors, rollback detectors, proper scores, PIT and calibration, deflated Sharpe, success-rate intervals and Pareto ranking, as a stdlib-only library with no campaign wiring.
- [Multi-objective scoring](multi-objective-scoring.md): locked objectives and constraints, Pareto ranks, intervals and hypervolume in one digest-bound record, as a Python library beside the gate score.
- [Control API and MCP quickstart](api-mcp-quickstart.md): call the API with `curl`, connect an MCP
  client, run the smoke checks and troubleshoot; then [error responses](control-api-errors.md).
- [Records API](records-api.md), [agent authority](agent-authority-interface.md),
  [provenance](agent-provenance-interface.md) and [runtime bindings](runtime-bindings-interface.md).
- [Gate evidence](gate-evidence.md): split locks, leakage audits, per-seed metrics,
  replicate aggregates, bound (version-2) gates and research-program spend.
- [Admission](execution-admission.md), [capability policy](agent-capability-policy.md),
  [runtime admission v2](runtime-admission-v2.md), [CPU runtime](cpu-runtime.md) and [guard evidence](guard-phase-evidence.md).
- [External oracles and calibration](external-oracles.md): synthetic-only library for
  owner-released physical requests, signed receipts, settlement artifacts and calibration checks.
- [Robotics module](robotics-module.md): optional read-only research packages; no robot
  control, and disabled until the owner enables it.
- [Multi-fidelity cascades](multi-fidelity-cascades.md): candidate outcomes, locked
  promotion rules, committed audit nonces, recomputation checks and deterministic replay, with
  control API routes and commands.
- [Adaptive series, experience batches and compute profiles](adaptive-series-and-compute-profiles.md):
  checks for search rounds, training records and lease budgets, with control API routes and
  commands that read stored campaigns and lineage. They start nothing and contact no provider.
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
