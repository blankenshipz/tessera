# Tessera

**Run agent-assisted experiments. Keep a scientist's record.** Tessera is a self-hosted control plane
that ties each experiment's plan, approval, execution, cost, evidence and decision together in one
durable research ledger.

[Quickstart](#quickstart) · [What you can do](#what-you-can-do-with-tessera) ·
[Documentation](docs/README.md) · [Contributing](CONTRIBUTING.md) · [License](LICENSE)

> **Status: developer alpha.** Self-hosted, single-owner, [MIT licensed](LICENSE), run from source.
> It is ready for local evaluation, not for production. See [status and limits](#status-and-limits).

![Experiments workspace with a controlled test design, goal and success criterion](docs/assets/alpha-design.png)

*The desktop app on a real local control service, with synthetic test records. No experiment ran and no
model was called for this picture.*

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

## Quickstart

You need Python 3.11+, [uv](https://docs.astral.sh/uv/getting-started/installation/), and, for the
desktop app, Node **22.12.0+** and npm. The commands work on macOS and Linux.

```sh
git clone https://github.com/blankenshipz/tessera
cd tessera
```

### Local desktop/control setup

Install the locked dependencies, create a private state directory once, and start the control service:

```sh
uv sync --locked --extra mcp
uv run --locked tessera init --state-dir .tessera
uv run --locked tessera serve --state-dir .tessera --port 8765
```

In a second terminal, start the desktop app:

```sh
npm ci --prefix desktop
npm start --prefix desktop
```

Choose **Connect**, enter `http://127.0.0.1:8765`, and select `.tessera/owner.header` with the file
picker. That file is your private owner credential: never paste its contents into a chat, a command or
an agent.

Run `init` only once. On later starts, run only `serve` and the client.

### Or use a browser

With the control service running, start the web interface from the same checkout:

```sh
uv run --locked python -m tessera_control.web_server
```

Open `http://127.0.0.1:8780` and sign in with the same `owner.header` file.

### Next steps

- [Full quickstart](docs/quickstart.md): create a project, record a design, review results,
  troubleshoot.
- [Installation](docs/installation.md): choose between desktop, browser, phone and a self-hosted
  service.
- [Campaigns](docs/campaigns.md): run staged work after one approval.
- [API and MCP quickstart](docs/api-mcp-quickstart.md): connect your own agent or script.
- Cloud GPU and CPU stages on Salad are an opt-in, billable path with their own setup: start with the
  [Salad operator setup](docs/salad-operator-setup.md) and the [Salad runbook](docs/salad-proxy.md).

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

### Domain packs, such as quantitative trading research

Install a module to add domain rules to the same ledger. The Trading module covers point-in-time data,
walk-forward backtests, policy evaluation and stress tests, sealed holdouts, error budgets and a
forward tournament with simulated paper execution.

- **Start here:** [Trading module](docs/trading-module-v1.md) and the
  [operator guide](docs/trading-operator-guide.md). To bring in dated data for any domain, see
  [research data](docs/research-data.md).
- **Limit:** research, backtest and paper only. There is no live order path and no broker connector. The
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

- **Start here:** the table below.
- **Limit:** clients differ in what they can decide. For example, administration is read-only on mobile.

## Use it from

| Client | Good for | Guide |
|---|---|---|
| **Desktop** (Electron) | The full workspace: designs, plans, campaigns, agents, administration | [Desktop](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md) |
| **Web** | The same workspace in a browser, including on a phone | [Web interface](docs/web-interface.md) |
| **Mobile** (iOS and Android, Expo) | Checking progress, approving campaigns and pausing agents away from your desk | [Mobile app](docs/mobile-app.md) |
| **CLI** (`tessera`) | Running the service, scripting campaigns and operations | [CLI reference](docs/cli-reference.md) |
| **REST API** | Your own tools and integrations | [API quickstart](docs/api-mcp-quickstart.md) |
| **MCP** (`tessera-mcp`) | Agents that read, propose and steer within their scopes | [MCP client contract](docs/mcp-client-contract.md) |

Common CLI reads, once the service is running:

```sh
uv run --locked tessera status --project-id PROJECT --owner-header .tessera/owner.header
uv run --locked tessera campaign list --project-id PROJECT --owner-header .tessera/owner.header
```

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

| Task | Guide |
|---|---|
| Install the service and a worker | [Installation](docs/installation.md), [worker deployment](docs/worker-deployment.md) |
| Run services under systemd | [systemd units](deploy/systemd/README.md), [agent platform](deploy/remote-agent-platform/README.md) |
| Serve the web interface to your own devices | [Web service](https://github.com/blankenshipz/tessera/blob/main/deploy/web/README.md) |
| Check and upgrade a deployment | [Deploy check](docs/deploy-check.md), [deploy upgrade](docs/deploy-upgrade.md) |
| Back up and recover | [Backup and recovery](docs/recovery.md) |
| Watch health and alerts | [Service health](docs/operations/health-and-alerts.md) |

## Documentation

The [documentation index](docs/README.md) lists every guide by task: getting started, clients, agents,
campaigns, API and MCP, research data and Trading, operations and troubleshooting. Release changes are
in the [changelog](CHANGELOG.md).

## Contribute

Tessera is open source, and outside contributions are welcome.

- **Star the repository** at <https://github.com/blankenshipz/tessera> if the idea is useful to you. It
  helps other researchers find it.
- **Open an issue** for a bug, a confusing page or a use case we should support. Say what you ran, what
  you expected and what happened. Leave out credentials and private research data.
- **Propose a first contribution:** improve a guide, fix a client rough edge, or add a
  [data connector](docs/research-data.md). Describe it in an issue first, including anything that
  changes a design contract. Pull requests are not accepted unless a maintainer asks for one, so
  agree the way to submit a change in the issue.
- **Set up a development environment** with [CONTRIBUTING.md](CONTRIBUTING.md), which covers setup,
  tests and the checks a change must pass.
- **Report vulnerabilities privately.** Follow [SECURITY.md](SECURITY.md); do not open a public issue.

[Support](docs/support.md) explains what to expect from maintainers.

## License

Tessera source is [MIT licensed](LICENSE). Bundled third-party runtimes keep their own license notices.
