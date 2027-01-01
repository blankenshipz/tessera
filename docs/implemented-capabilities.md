# Capabilities and limits

Tessera is a **single-owner developer alpha**, not a hosted or production platform.
The [quickstart](quickstart.md) is the supported starting point for local evaluation.
The [design](../DESIGN.md) describes the wider target; it is not an inventory of
completed features.

## Implemented components, grouped by researcher need

“Implemented” below means a component exists; it does not mean the full intended
agent-assisted journey has been demonstrated. Plan/run/monitor/review/revisit is
the organizing workflow, not a promise of one-click execution.

| Boundary | Implemented | Important limit |
|---|---|---|
| Local control | Authenticated API, tenant-scoped records, revisions, transactional events and idempotency | Bootstrap-owner bearer possession is not federated human login; owner rotation/account recovery is not provided |
| Research ledger | Versioned designs, studies, variants, linked measurements, a baseline-versus-intervention comparison with an uncertainty interval (arithmetic on recorded numbers, no decision), conclusions/corrections and bounded exports | A design or human-entered result is not an execution receipt or scientific validation |
| Desktop | Connect, project/design/study records, result inspection, quarantine review, separate custody release and export; campaign approval, rejection and cancel; hosted agents with pause, resume, stop, questions and log; operator health; modules and experiments ([guide](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md)) | Running a single task outside a campaign needs an API/operator handoff; native picker/save acceptance is distinct from renderer simulation |
| Web interface | The desktop workspace in a browser, including on a phone, through a small server that has no database and passes on only allowlisted routes ([guide](web-interface.md)) | Runs from a source checkout. Secret enrollment, credential issuance and Kubernetes namespace setup are desktop only; the server stops waiting for a slow answer after about 15 seconds |
| Mobile app | A native iOS and Android client (Expo) for projects, experiments, campaigns, approvals and hosted agents, with a read-only Trading view ([guide](mobile-app.md)) | Built from source. Automated checks use stubs, not a device, simulator or store build; administration is read-only except for revoking MCP connector access |
| Execution | Separately approved grants, target-bound admission, ordinary worker dispatch, durable operation journals and collection | Owned Docker Desktop CPU journeys are laptop-local; they do not prove independent-host or laptop-off support |
| Artifacts | Bounded intake, retained project objects, quarantine, explicit retrieval release and exact-byte access | Release does not classify data, approve publication or accept science; retention is not automatic deletion |
| Recovery | Consistent SQLite/object backups, opt-in scheduled backups with a retention policy, and verified restore to permanently held history | Restore does not fence the original writer/jobs and cannot promote a copy to active failover |
| Agents | Scoped identities, authority requests/grants, MCP stdio, A2A reference exchange, provenance and runtime binding checks; an admission-gated Anthropic Messages reasoning runtime with per-call receipts and a control-plane model-spend ledger (reserve, settle, release; per-call and daily caps); advisory research and code-review jobs; owner-signed approval delegations; a standing-loop library; an optional submit runner for owner-approved submissions; a tool registry with a deny-by-default allowlist per run; opt-in [hosted agents](hosted-agents.md) with operator caps, wakes, a resumable run log and a watchdog; an optional [delegated approver](delegated-approver.md) that asks for approvals under an owner-signed delegation. A person can pause, resume and stop an agent or kill a project's loop, and read the experiments that agents proposed, with their state and history ([loop control](agent-loop-troubleshooting.md)) | A recorded stop or kill is a request, not proof that the host acted. A catalog entry, peer response or signed binding is not proof of integrated planner/critic reasoning. Hosted agents are tested with scripted or fake models; no live research result is claimed for them. A hosted agent cannot approve its own work |
| Campaigns | Digest-pinned campaign specs, one human approval, platform runner for staged DAGs across providers (local Docker, self-hosted, opt-in Salad, plugin providers) with budget holds, standing and follow-on approvals, gates, program budget, MCP client reads, retries, data classes, cancel, restart and operational receipts ([campaigns](campaigns.md)); short results digests for one campaign or a labelled wave, and expansion of one template over arms and seeds | Salad GPU stages are refused unless the operator supplies Salad profiles; a receipt is operational evidence, not a scientific verdict; every campaign of a wave needs its own approval |
| Research modules | Installed modules are discovered from entry points (a broken one is listed, not fatal); they become active only when enabled for the instance after an approved proposal, and a project's campaigns may pin one only after the owner activates it on that project ([choose modules for a project](research-modules.md#choose-modules-for-a-project)), and the module digest covers package code, config schema and experiment. A direct decision is the instance root owner's; a delegated one needs the `modules:decide_delegated` scope, an owner-signed `module_rule`, no self-approval and remaining `max_approvals`, and is kept in an append-only ledger. Config is a validated schema with secret refs only. A spec pin is checked on every admission path and while running; a module's `lookahead_reidentification` check requires `as_of` and snapshot `available_at`. The control API, propose-only MCP tools, a desktop Modules page and a headless owner CLI list status, submit proposals, and preview pending approvals with the running campaigns a change would stop. Trading ships as the separate `tessera-trading` distribution and can be enabled for data only, before a plan is locked ([ADR 0192](decisions/0192-research-modules.md)) | A packaged module is not live by default; an agent decides only under an owner delegation; availability is snapshot-level; a campaign that pins a module is refused unless every check the module requires has a verifier and passes, and the checks prove recorded structure, not scientific quality |
| Experiments | One Experiment concept with types `run` (the existing goal-to-decision ledger), `plan`, and `gate`. Plan and gate experiments are domain-neutral objects (question, universe, dates with test and look dates, same-days comparison, statistic, test, mid-test event and void-day rules, evidence class, what a pass would not show) that modules extend with vocabulary only. Locking a plan or gate is the instance owner's, or follows an owner-signed delegation with an `experiment_rule`; a locked experiment never changes, and a change is a new version with a required reason that counts as an attempt. Agents can read, propose and withdraw only. Trading requires a locked plan (`experiment_ref`). The owner locks or rejects from the desktop Experiments page or the headless `tessera experiments` CLI, sees which enabled modules a lock would stop first, and optional machine-readable gate `criteria` and plan `kill_conditions` can be judged read-only against observed metrics. Control API is unified under `/experiments` (`?type=` defaults to `run`; `/experiment-definitions` is a plan/gate alias) with propose-only MCP tools ([ADR 0194](decisions/0194-experiments.md)) | Attempts are counted per experiment, not yet corrected across experiments; admission checks that a bound gate's bars are declared and measured, not that they are met |
| Attempt ledger | An optional program groups experiments so attempts can be counted across an experiment and module family and a reserved ErrorBudget can be spent honestly in a fixed front-loaded order; enrollment is permanent; owner exclusions require a recorded reason. The scoring harness applies an explicit turn cost, tags results live/replay/revised (never pooled), and reports a moving-block bootstrap interval. Control API at `/attempt-programs` (distinct from `/experiments`) and propose-only MCP tools that reuse `experiments:read` and `experiments:propose`. Spending a reserved test, excluding an attempt, and approving an enrollment are the instance owner's ([ADR 0341](decisions/0341-attempt-ledger.md)) | A campaign's runs are counted when it completes; if the ledger refuses, the campaign still completes and an alert stays raised. There is no delegation rule and no client view |
| Research connectors and dated rows | A domain-neutral connector kit: adapters fetch and normalize, the kit stamps download times, keeps raw bytes in content-addressed custody before parsing, and appends dated rows (`known_at`, `event_time`, `recorded_at`, release) to a hash-chained, append-only log. Corrections append a release and close the old row; in-place vendor revisions and late arrivals are re-stamped and reported; a bad batch halts with no rows. `as_of(T)` returns exactly what was knowable at T, and a cut of it is a snapshot whose availability admission re-derives from its rows. Admission checks every campaign input, the bound plan's test window and walk-forward fold train ends. Agents propose ingests and cuts through `/data/*`, MCP tools or the owner's `tessera data …` commands; only the owner runs them, within per-connector rate and cost limits, with vendor keys named in operator config. The owner can also validate an ingest without writing rows, replay a kept download, close stale requests and repeat a failed copy to storage ([guide](research-data.md)). A local file adapter ships in core; SEC EDGAR company facts, FRED/ALFRED and Tiingo news and end-of-day price adapters ship as the separate `tessera-connector-edgar`, `tessera-connector-fred` and `tessera-connector-tiingo` distributions ([ADR 0199](decisions/0199-research-connectors-and-dated-rows.md)) | Availability is declared, not proven (the control plane does not hold the log); licence tags are declared vocabulary only and never gate providers; no delegated run rule, scheduled runner, entity master or coverage audit; chunked dated-rows snapshots are refused |
| Agent Sandbox | Opt-in direct adapter targeting upstream v1.0.6 one-shot network-none Sandboxes | Component-tested; live controller/CRD/isolation acceptance, warm pools and reasoning/input credential delivery are not established |

Read these components by the work you need to do:

- **Plan:** research-ledger designs, baselines, variants and criteria keep the
  method explicit before a run; local control owns revision and authority checks.
- **Run and monitor:** execution grants, admission, worker dispatch and journals
  govern bounded attempts; the desktop inspects results but needs the separate
  API/operator handoff to execute.
- **Review and decide:** artifact custody enables exact-byte inspection; linked
  measurements, human conclusions and corrections preserve the decision without
  treating retrieval release as scientific acceptance.
- **Revisit:** durable project records and exports let you return without command
  replay; held backup/restore is recovery evidence, not active failover.
- **Delegate:** hosted agents propose and submit within caps, and a person can pause or stop
  them. This is not a demonstrated integrated planner/critic loop.
- **Read Trading state:** optional read-only REST, MCP and CLI [reads](trading-api-and-mcp.md) show the
  module summary, inspection views and a dry-run preview. They are observations, not approvals. Trading
  covers research, backtest and paper only.

## Demonstrated journeys and evidence limits

The [tabular starter](tabular-starter.md) offers a bounded baseline/intervention
workflow. Local CPU and Kubernetes observations used synthetic data/identities;
successful execution did not establish scientific validity. Screenshots in the
[repository overview](../README.md) use a real backend but simulated platform
selection/save interactions. Native OS dialogs remain a separate acceptance gate.

## Design status matrix

| Design area | Current boundary | Remaining acceptance |
|---|---|---|
| Start/adopt work and research records | Local API and desktop records; explicit source/data declarations | Complete representative research pilot and measured researcher effort |
| Approve and execute | Exact revisions, grants, reservation/admission and worker custody | Selected always-on host, real isolation/capacity, restart/cancel and laptop-off journey |
| Discuss and steer | Deterministic provider-disabled paths; proposal and review interfaces; advisory review and code-review job findings (proposals, not verdicts) and the reasoning runtime's receipted, spend-capped calls; opt-in hosted agents that propose and submit within caps | Genuine supervised reasoning and independent critic integration |
| Identity and transport | Local owner/scoped agents, stdio MCP and reference-only A2A | Production owner/private-resource integration, organization sessions/revocation and supported remote deployment |
| Review and recover | Human review, correction lineage, export and held restore | Supported recovery objectives, retention operations and target-specific incident drills |
| Release and operations | Source packaging and reproducible-check tooling | Signed artifact/update verification, independent security review and production service commitments |

These remaining items are **planned or unverified**, not features established by
the local demonstrations. The intended loop includes an agent proposing a bounded
intervention, supervised execution, independent critique and a human decision;
today's records, adapters and tests do not demonstrate that integrated loop.

“Remote” in architecture can mean outside Electron on the same laptop. An
independent-host target is a different machine; laptop-off acceptance additionally
needs observed continuity while the laptop is off/disconnected. Neither a remote
API shape nor Docker Desktop Kubernetes establishes those outcomes.

## Safety boundaries

- Approval, an execution grant, admission, credential delivery, artifact custody,
  cost settlement and scientific acceptance are separate decisions. An agent may
  propose; it cannot approve its own work or broaden authority after a lost reply.
- Provider activation is disabled by default. Deterministic/provider-disabled
  paths must report that honestly. Internal integer-cent reservations are not a
  provider spending cap; unknown usage/termination stays unknown. No billing-mode
  or API-key fallback follows from a grant.
- Strict runtime admission v1 remains the default. v2 needs explicit human opt-in
  and required local guard/quota/runtime proof. A missing trusted runtime adapter
  denies admission; a generated profile or self-attestation cannot replace it.
- Request/artifact caps do not bound aggregate database, object, journal or backup
  capacity. Operators must monitor private storage; see [local safeguards](launch-readiness.md).
- Source changes are not evidence that an installation was upgraded. Observe the
  installed target from its migration module and state schema from a backup
  manifest; use the matching
  release for backup/restore and explicit migration, never edit schema metadata.

See [compatibility](compatibility-matrix.md), [operator setup](runtime-operator-setup.md),
[recovery](recovery.md) and the [release checklist](release-checklist.md). Local
component tests, installed-package checks, live target runs and native-device
checks are different evidence; none alone closes product acceptance.
