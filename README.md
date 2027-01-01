# Tessera

**Run agent-assisted experiments. Keep a scientist's record.** Tessera is a self-hosted control plane
that ties each experiment's plan, approval, execution, cost, evidence and decision together in one
durable research ledger.

Use it to run **reproducible, autonomous research**: hosted agents that work inside caps you set and
bring open decisions to your inbox, on a domain-neutral core with optional packs for quantitative
trading, materials science, robotics and world simulation.

**[Start in five minutes](#your-first-five-minutes)** · [Use cases](#pick-your-use-case) ·
[What you can do](#what-you-can-do-with-tessera) · [Adopt it](#adopt-tessera-step-by-step) ·
[Documentation](docs/README.md) · [Contributing](CONTRIBUTING.md) · [License](LICENSE)

> **Status: developer alpha.** Self-hosted, single-owner, [MIT licensed](LICENSE), run from source.
> It is ready for local evaluation, not for production. See [status and limits](#status-and-limits).

![Experiments workspace with a controlled test design, goal and success criterion](docs/assets/alpha-design.png)

*The desktop app on a real local control service, with synthetic test records. No experiment ran and no
model was called for this picture.*

## Your first five minutes

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/getting-started/installation/), on macOS or Linux.
No Node, cloud account, model key or payment is needed. The first dependency download can take longer.

**1. Install and start the control service.** Leave it running.

```sh
git clone https://github.com/blankenshipz/tessera
cd tessera
uv sync --locked --extra mcp
uv run --locked tessera init --state-dir .tessera
uv run --locked tessera serve --state-dir .tessera --port 8765
```

**2. Start the web interface** in a second terminal, from the same directory:

```sh
uv run --locked python -m tessera_control.web_server
```

**3. Sign in.** Open `http://127.0.0.1:8780` and choose the file `.tessera/owner.header`. It is your
private owner credential: never give it to an agent or paste it into a chat or a command.

**4. Create a project.** Choose **Create your first project**, name it, and choose **Create project**.

**5. Open Inbox & involvement.** Decisions that need you will appear here. A new project has none, and
its level is hands-on: you decide everything.

You now have a private research ledger on your own machine. Nothing has run and nothing was spent. Run
`init` only once; on later starts, run only `serve` and the web interface.

### What to try next

**Two walkthroughs, from start to cleanup:**

- **[Your first autonomous agent with Owner Inbox guardrails in 10 minutes](docs/first-agent-with-owner-inbox.md):**
  give an agent tool and spend limits, answer its question in your inbox, read its memory, and stop it.
  It uses a script, so it needs no model key.
- **[Connecting an external MCP tool safely with scoped grants](docs/connect-external-mcp-tool.md):**
  register, inspect, admit and restrict a third-party server. Agents can use only one that needs no credential; the page also
  shows scoped access to Tessera itself, which works today.

| Next | Guide |
|---|---|
| Record a question, a baseline and a success criterion | [Full quickstart](docs/quickstart.md#everyday-use-plan-monitor-review-and-revisit) |
| Run staged work after one approval | [Campaigns](docs/campaigns.md), with a [worker](docs/worker-deployment.md) |
| Choose what may be decided without you | [Involvement levels](docs/involvement-levels.md) and the [owner inbox](docs/owner-inbox.md) |
| Approve from your phone, with no public port | [Mobile and remote operations](docs/use-cases/mobile-and-remote-operations.md) |
| Connect your own agent or script | [API and MCP quickstart](docs/api-mcp-quickstart.md) |
| Let Tessera host an agent, first with a scripted model | [Agent setup](docs/agent-onboarding.md) |
| Try paper-only trading research | [Trading module](docs/trading-module-v1.md) |

### Or use the desktop app

The desktop app also needs Node **22.12.0+** and npm. With the control service running:

```sh
npm ci --prefix desktop
npm start --prefix desktop
```

Choose **Connect**, enter `http://127.0.0.1:8765`, and select `.tessera/owner.header` with the file
picker. [Installation](docs/installation.md) compares desktop, browser, phone and a self-hosted service.

Cloud GPU and CPU stages on Salad are an opt-in, billable path with their own setup: start with the
[Salad operator setup](docs/salad-operator-setup.md) and the [Salad runbook](docs/salad-proxy.md).

## New in v0.170

| Capability | What you can do now | Limit |
|---|---|---|
| **Inbox and involvement** on Desktop, Remote Web and Mobile | Decide what waits for you, and [choose a level](#choose-how-much-you-decide) from hands-on to autonomous | A level above hands-on needs a delegation you signed |
| **[MCP connector hub](docs/mcp-connector-hub.md)** | Register, test, admit, review and revoke third-party tool servers | Agents can use only servers that need no credential |
| **Trading setup** on every client | See [what is ready, what is missing](docs/trading-clients.md#is-trading-ready) and the next step | Research and paper only |

[Agent memory and context search](docs/agent-memory.md) arrived in v0.169. The
[changelog](CHANGELOG.md) has every change.

## Why Tessera

Agents can suggest a change or produce an output in minutes. The harder questions come later: what
actually ran, how it differed from the baseline, what it cost, what the evidence supports, and why you
chose the next step. Tessera is for researchers and research engineers who want to delegate that work
without losing track of the answers.

- **The plan is fixed before the run.** A design or campaign is versioned and identified by a digest.
  Changing what was approved makes a new version that needs its own approval.
- **Agents propose; people decide.** An agent can never approve its own work. Approval comes from a
  person, or from a written delegation that a person signed, with caps the platform enforces.
- **Every attempt leaves a record.** Receipts list inputs, outputs, attempts, costs and decisions.
  Failed, unknown and inconclusive runs stay visible and are not counted as results.
- **It runs on your machines.** The control service, database and artifacts are yours. Cloud compute
  and model providers are opt-in and off by default.
- **Domains plug in.** Research modules, data connectors and storage providers are separate packages, so
  the core stays small and domain-neutral.

## Pick your use case

Each guide follows one realistic scenario from setup to decision. It says what is recorded, what you
decide and what does not work yet.

| You want to | Guide | Know this first |
|---|---|---|
| Let an agent propose and submit ML or research campaigns, within tool allowlists and spend caps, and escalate to you | [Autonomous research agents](docs/use-cases/autonomous-research-agents.md) | Tested with scripted or fake models |
| Research trading ideas on point-in-time data, with filing events, robustness checks and repeatable paper days | [Quantitative trading research](docs/use-cases/quantitative-trading-research.md) | Research, backtest and paper only: no live order path; a paper day needs a qualified model |
| Screen materials, compare robot policies or judge simulated worlds, from cheap checks to expensive ones | [Physical AI, materials and simulation](docs/use-cases/physical-ai-materials-and-simulation.md) | Some parts are Python libraries that the control service does not call yet |
| Check generated scenes and data splits, then compare two robot policies | [Robotics and world simulation](docs/use-cases/robotics-world-simulation.md) | You bring the simulator, training code and data |
| Follow and approve work from a browser or phone | [Mobile and remote operations](docs/use-cases/mobile-and-remote-operations.md) | The mobile app is built from source and has no push notifications |
| Connect a coding agent, script or CI job with its own narrow credential | [MCP and API integration](docs/use-cases/mcp-and-api-integration.md) | `tessera-mcp` runs over stdio; there is no hosted MCP endpoint |

## What you can do with Tessera

### Reproducible model experiments

Ask whether one change beats a baseline on the same data and the same evaluation. Record the question
and success criterion first, pin the inputs by digest, run both arms, then compare the recorded numbers
with sample sizes and a 95% interval. Record the decision to continue, revise or reject, with the
evidence for and against it.

- **Start here:** [tabular starter](docs/tabular-starter.md), then [campaigns](docs/campaigns.md) and
  [gate evidence](docs/gate-evidence.md).
- **Limit:** a complete record is not scientific validity. Tessera does the arithmetic on recorded
  numbers and never issues a verdict.

### Agent-driven research loops, with you in the loop

Let a hosted agent wake on a schedule or an event, work towards a standing goal, propose experiments and
submit campaigns inside caps you set. You read its proposals, answer its questions, approve or reject,
and can pause or stop it at any time. You can also connect an agent you already use over MCP.

- **Start here:** [hosted agents](docs/hosted-agents.md) and
  [setting one up](docs/agent-onboarding.md), or the [supervised loop](docs/supervised-loop.md) for
  your own MCP client.
- **Limit:** hosted agents are tested with scripted or fake models. No live agent research result is
  claimed.

### Choose how much you decide

Start by approving everything yourself, then hand over more as you gain trust. Set a level for a
project, and stricter ones for single campaigns or agents.

| Level | Who decides |
|---|---|
| `hands_on` | You decide everything |
| `escalation` | A delegation you signed decides what its terms and caps cover; the rest comes to your inbox |
| `autonomous` | The same, plus amendments to locked experiments if the signed terms allow them |

The lowest level that is set wins, and no level grants anything by itself. Without a usable
[delegation](docs/delegated-approver.md), `hands_on` applies. With no level set, signing one makes
the level `escalation`, so set `hands_on` first if you want to keep deciding everything. The same
**Inbox & involvement** view is on Desktop, Remote Web and Mobile.

- **Start here:** [involvement levels](docs/involvement-levels.md) and the
  [owner inbox](docs/owner-inbox.md).
- **What the agent sees:** a hosted run is told the
  [level that applies to it](docs/involvement-levels.md#which-level-applies), and
  `describe_capabilities` shows it. Its start-up brief still shows `hands_on`. Being told a level allows
  nothing: the control plane checks each delegated decision itself.

### Agent memory that lasts between runs

Agents can save facts, lessons, decisions and handoffs in the project's own records and search them
later. A run that starts from a wake opens with a brief: your instructions, the last handoff, open work
and pinned memory.

- **Start here:** [agent memory, context and tools](docs/agent-memory.md).
- **Limit:** memory is untrusted data, not evidence. It grants no authority and answers no approval.

### Third-party tools, denied by default

Register MCP servers run by others and review what each one declares before you admit it. Admitting a
server gives no agent access: that takes a grant for one agent in one project. The design checks every
call against the grant and records it for audit.

- **Start here:** the [connector hub](docs/mcp-connector-hub.md) and its
  [screens](docs/mcp-connectors-ui.md).
- **Limit:** **agents can use only servers that need no credential,** once you deploy the
  [broker](docs/mcp-broker.md), connect and grant the server, and
  [turn the tools on](docs/mcp-connector-hub.md#turn-it-on). OAuth sign-in cannot start, and the broker
  does not open sealed tokens yet.

### Domain packs, such as quantitative trading research

Install a module to add domain rules to the same ledger. The Trading module covers point-in-time data,
walk-forward backtests, policy evaluation and stress tests, sealed holdouts, error budgets and a
forward tournament with simulated paper execution.

| Pack | Adds | Boundary |
|---|---|---|
| [Trading](docs/trading-module-v1.md) | Dated data, backtests, diagnostics and simulated paper trading | No live orders and no broker connector |
| [Materials science](docs/materials-module.md) | Structures, stability and novelty claims, a screening cascade and lab reconciliation | No simulator and no instrument control |
| [Robotics](docs/robotics-module.md) | Episodes, an evaluation ladder and paired policy comparisons | Never moves a robot |
| [World simulation](docs/worldsim-module.md) | Scene checks, and separate visual, physical and downstream scores | Generates and renders nothing |

Every pack is optional and inactive until its enable proposal is approved on your instance.

**How Trading stays paper-safe:**

- **Data only first.** Until you select a Trading plan, the module can load data but run nothing that
  needs a plan.
- **Keys stay out of configuration.** Data-source keys are private files on the control host, and the
  configuration names them only by reference. There are no broker credentials to hold.
- **Paper is the ceiling.** Enabling the module or locking a plan permits research and
  [simulated fills](docs/trading-paper-execution.md). It does not lead to live trading: `live` is always
  refused, and no setting or approval changes that.

- **Start here:** [Trading module](docs/trading-module-v1.md) and the
  [operator guide](docs/trading-operator-guide.md). To bring in dated data for any domain, see
  [research data](docs/research-data.md).
- **Limit:** simulated results are not evidence of what a broker would have done. The
  security master is experimental. Nothing here is investment advice.

### Campaigns across local and cloud compute

Describe a set of stages with a budget cap, retries and stop rules. After one approval, the platform
runs each stage on local Docker, on a server you operate, or on a cloud provider you have configured.
Only providers listed in the approved spec are used, and data rules decide what each may receive.

- **Start here:** [campaigns](docs/campaigns.md), [campaign providers](docs/campaign-providers.md) and
  [provider trust](docs/provider-trust.md).
- **Limit:** cloud stages are refused until an operator supplies provider profiles, and they cost money.
  GPU stages on a [self-hosted machine](docs/operations/gpu-host-setup.md) and the optional RunPod
  provider have no recorded live run.

### One control plane, many clients

Approve a campaign from your phone, read evidence in a browser, script a sweep from the terminal and let
an agent follow it over MCP. All of them use the same service, the same permission checks and the same
records.

For your phone, use Remote Web or the mobile app over Tailscale. Both services stay on loopback, and
`tailscale serve` offers them over HTTPS to your own devices only. Do not use `tailscale funnel`, which
publishes to the internet.

- **Start here:** the table below, or [mobile and remote operations](docs/use-cases/mobile-and-remote-operations.md)
  for a phone.
- **Limit:** clients differ in what they can decide. On mobile, administration is read-only except for
  revoking MCP connector access. There are no push notifications, so open the inbox to see what waits.

## Use it from

| Client | Good for | Guide |
|---|---|---|
| **Desktop** (Electron) | The full workspace: designs, plans, campaigns, agents, administration | [Desktop](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md) |
| **Web** | The same workspace in a browser, including on a phone | [Web interface](docs/web-interface.md) |
| **Mobile** (iOS and Android, Expo) | Checking progress, deciding inbox items, approving campaigns and pausing agents away from your desk | [Mobile app](docs/mobile-app.md) |
| **CLI** (`tessera`) | Running the service, scripting campaigns and operations | [CLI reference](docs/cli-reference.md) |
| **REST API** | Your own tools and integrations | [API quickstart](docs/api-mcp-quickstart.md) |
| **MCP** (`tessera-mcp`) | Agents that read, propose and steer within their scopes | [MCP client contract](docs/mcp-client-contract.md) |

Common CLI reads, once the service is running:

```sh
uv run --locked tessera status --project-id PROJECT --owner-header .tessera/owner.header
uv run --locked tessera campaign list --project-id PROJECT --owner-header .tessera/owner.header
```

## Adopt Tessera step by step

Start small. Each step is useful by itself, and none commits you to the next.

1. **Evaluate it locally.** Take the [first five minutes](#your-first-five-minutes), then record one real question and its
   success criterion.
2. **Run one campaign by hand.** Add a [worker](docs/worker-deployment.md), then submit, approve and read
   one [campaign](docs/campaigns.md) on local Docker.
3. **Connect your own agent or scripts.** The
   [API and MCP quickstart](docs/api-mcp-quickstart.md) goes from `curl` to a checked MCP connection. Give
   an agent its own credential, never the owner's.
4. **Host an agent.** Begin with a scripted model and no model cost: [set one up](docs/agent-onboarding.md),
   then handle its questions and approvals in the [owner inbox](docs/owner-inbox.md).
5. **Move to a server you operate.** Start with [installation](docs/installation.md#choose-your-path), and
   read the [production prerequisites](docs/launch-readiness.md) before you rely on it.
6. **Add your domain.** Enable a pack above, or
   [write a module package](docs/research-modules.md#write-a-module-package) with your own vocabulary,
   plan format, routes, tools and commands.
7. **Tell us what is missing.** Open an issue with your use case, or [contribute](#contribute).

## How it works

```mermaid
flowchart LR
  Q[Question and baseline] --> P[Plan or campaign spec]
  A[Agent proposal] --> P
  P --> R{Person or signed<br/>delegation approves}
  R -->|rejected| P
  R -->|approved| X[Workers run<br/>admitted stages]
  X --> E[Receipts, measurements<br/>and artifacts]
  E --> D[Human decision:<br/>continue, revise, reject]
  D --> Q
```

Tessera has three planes:

- **Clients** (desktop, web, mobile, CLI, MCP) send commands and show records. They hold no authority.
- **The control plane** (`tessera serve`) owns revisions, permissions, approvals, budgets, events and
  receipts, in a private state directory.
- **The execution plane** (workers and provider executors) runs only work that was admitted.

Approval, execution, release of outputs, cost settlement and scientific acceptance are separate
decisions. An approval does not show that a run happened, and a stop request is not a confirmed stop.
Read the [architecture overview](docs/architecture.md) for the services and their state, and
[DESIGN.md](DESIGN.md) for the contracts.

![Synthetic human-reported failed and inconclusive observations, with no execution observed](docs/assets/alpha-results.png)

*Failed and inconclusive observations stay visible and attributed. Synthetic records again.*

## Status and limits

Tessera is under active development. What to expect today:

- **Local evaluation is the supported starting point:** a control service, a client, and bounded CPU
  work in local Docker.
- **Source only.** There is no hosted service, published package or signed binary.
- **Single owner.** The owner credential is a private file, not an organization login.
- **Providers are off by default.** Cloud compute and live models need explicit operator setup, budgets
  and credentials.
- **Agents are opt-in** and tested with scripted or fake models.
- **Traceability is not validity.** A receipt shows what was recorded, not that a method is sound or a
  conclusion is right.
- **Some parts are frozen lab code,** such as the Kubernetes profile and the A2A peer
  ([ADR 0033](docs/decisions/0033-freeze-over-built-planes.md)).

[Capabilities and limits](docs/implemented-capabilities.md) has the detailed list.

## Deploy and operate

**Self-hosting starts at [Installation](docs/installation.md#choose-your-path).** It lists the parts in
order: control service, worker, web access, then optional agent services. There is no hosted version, so
the machines, the data and the credentials stay yours.

| Task | Guide |
|---|---|
| Install the service and a worker | [Installation](docs/installation.md), [worker deployment](docs/worker-deployment.md) |
| Run services under systemd | [systemd units](deploy/systemd/README.md), [agent platform](deploy/remote-agent-platform/README.md) |
| Serve the web interface to your own devices | [Web service](https://github.com/blankenshipz/tessera/blob/main/deploy/web/README.md) |
| Check and upgrade a deployment | [Deploy check](docs/deploy-check.md), [deploy upgrade](docs/deploy-upgrade.md) |
| Back up and recover | [Backup and recovery](docs/recovery.md) |
| Watch health and alerts | [Service health](docs/operations/health-and-alerts.md) |

## Documentation

The [documentation index](docs/README.md) lists every guide by task: use cases, getting started, clients,
agents, campaigns, API and MCP, research data and Trading, operations and troubleshooting. Release changes are
in the [changelog](CHANGELOG.md).

## Contribute

Tessera is open source, and outside contributions are welcome.

- **Star the repository** at <https://github.com/blankenshipz/tessera> if the idea is useful to you. It
  helps other researchers find it.
- **Open an issue** for a bug, a confusing page or a use case we should support. Say what you ran, what
  you expected and what happened. Leave out credentials and private research data.
- **Propose a first contribution:** improve a guide, fix a client rough edge, or add a
  [data connector](docs/research-data.md) or a
  [domain module](docs/research-modules.md#write-a-module-package). Describe it in an issue first,
  including anything that changes a design contract. Pull requests are not accepted unless a maintainer asks for one, so
  agree the way to submit a change in the issue.
- **Set up a development environment** with [CONTRIBUTING.md](CONTRIBUTING.md), which covers setup,
  tests and the checks a change must pass.
- **Report vulnerabilities privately.** Follow [SECURITY.md](SECURITY.md); do not open a public issue.

[Support](docs/support.md) explains what to expect from maintainers.

## License

Tessera source is [MIT licensed](LICENSE). Bundled third-party runtimes keep their own license notices.
