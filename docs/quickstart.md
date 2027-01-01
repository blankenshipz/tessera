# Tessera local alpha quickstart

## Your first five minutes

This path uses a browser. You need macOS or Linux, Python 3.11+ and
[uv](https://docs.astral.sh/uv/getting-started/installation/), but not Node, a cloud account or a model
key. The first dependency download can take longer.

1. **Install, then start the control service.** Leave it running.

   ```sh
   git clone https://github.com/blankenshipz/tessera
   cd tessera
   uv sync --locked --extra mcp
   uv run --locked tessera init --state-dir .tessera
   uv run --locked tessera serve --state-dir .tessera --port 8765
   ```

2. **Start the web interface** in a second terminal, from the same directory:

   ```sh
   uv run --locked python -m tessera_control.web_server
   ```

3. **Sign in.** Open `http://127.0.0.1:8780` and choose the private file `.tessera/owner.header`.
4. **Create a project.** Choose **Create your first project**, enter a name, and choose **Create project**.
   Later, use the **+** beside **Projects**.
5. **Open Inbox & involvement.** What needs your decision will appear here. A new project has nothing
   waiting, and its effective level is hands-on: you decide everything.

**You are done when** the project is selected and the inbox opens with nothing waiting. No experiment ran
and no model was called. If a step fails, see [troubleshooting](#troubleshooting-and-limits).

**Next:** [record a design](#everyday-use-plan-monitor-review-and-revisit), or choose from the
[next steps](#next-steps).

## Choose your path

Every path starts with the same local control service. Set it up once
([below](#prerequisites-and-setup)), then add the client you want.

| You want to | Do this |
|---|---|
| Use the desktop app on your computer | Continue with [prerequisites and setup](#prerequisites-and-setup) |
| Use a browser | Follow [the first five minutes](#your-first-five-minutes) |
| Use an iOS or Android phone | Start the service, then run the [mobile app](mobile-app.md) in Expo Go |
| Use a terminal, script or agent | Start the service, then see the [CLI reference](cli-reference.md) or the [API and MCP quickstart](api-mcp-quickstart.md) |
| Run it on a server you operate | Read [installation](installation.md) first |

## What this quickstart covers

Use this path to preserve the question, method and evidence behind your next research
decision, rather than reconstructing them from chat and result folders. This is
one developer-alpha path: start a local control service, open the desktop,
create a project and experiment design, then inspect results from a separately
authorized baseline. The app does not itself issue execution grants or establish
production readiness. Renderer checks used a real authenticated backend but
simulated platform interactions; native macOS picker/save acceptance is separate.

For example, ask whether one preregistered coefficient change improves a tabular
predictor against its baseline on unchanged data splits. The
[tabular starter](tabular-starter.md) specifies that bounded engineering example.
The expected result here is a durable design and, after the separate authorized
execution handoff, inspectable measurements and output records—not an autonomous
agent run or a scientifically validated conclusion.

## Prerequisites and setup

Install Python 3.11+, [uv](https://docs.astral.sh/uv/getting-started/installation/),
Node 22.12.0+, and npm. These steps work on macOS and Linux; only secret enrollment through the
Keychain needs macOS. The Python control service and Electron desktop are
separate installs. If you completed the first five minutes, skip `uv sync` and `init`
and go to the desktop commands below. Otherwise, from a trusted Tessera checkout:

```sh
uv sync --locked --extra mcp
uv run --locked tessera init --state-dir .tessera
```

Initialize **once in a new state directory**; `init` refuses an existing one.
Keep `.tessera/owner.header` private. It is the local control credential: select
the file when you sign in, and never paste its contents into the app, a terminal
command, chat, or an agent. On later starts, run only:

```sh
uv run --locked tessera serve --state-dir .tessera --port 8765
```

Leave it running; Ctrl-C stops it. To check the state directory at any time, or the serve arguments
without starting anything:

```sh
uv run --locked tessera deploy-check --state-dir .tessera
uv run --locked tessera serve --state-dir .tessera --port 8765 --check-config
```

In another terminal, install and launch the desktop:

```sh
npm ci --prefix desktop
npm start --prefix desktop
```

In the sidebar's **Control plane** panel, choose **Connect**, use the endpoint
`http://127.0.0.1:8765`, and select `.tessera/owner.header` with the native file
picker. Confirm the displayed account/organization. The app does not start or
initialize the service for you. For an existing service, use only the endpoint
and private credential file supplied by its operator.

### Open it in a browser

The web interface shows the same workspace without Electron or Node. Keep the control service running, and
from the root of the checkout run:

```bash
uv run --locked python -m tessera_control.web_server
```

Open `http://127.0.0.1:8780` and sign in with the private `.tessera/owner.header` file. The
[web interface guide](web-interface.md) covers sessions, options and reaching it from a phone.

## Everyday use: plan, monitor, review and revisit

The project opens in **Experiments**. The sidebar groups projects and research
destinations. Use **Plans & decisions** for proposals and
human review, **Inbox & involvement** for what waits for you and how much may be
decided without you, **Research ledger** for studies and findings, **Conversation** for
coordinator/thread records, and **Operations** for workers and remote recovery.
**Administration** is a separate destination; **Return to research** restores the
research view. Connection/recovery warnings remain outside these views. Switching
views does not change authority or run work. Expand **Identifiers & provenance**
for full design IDs/digests and **Historical design revisions** for prior designs;
unresolved states and custody warnings remain visible.

Choose **Appearance** at the bottom of the sidebar to select **System**, **Light**
or **Dark**, and a **Plum**, **Lagoon** or **Graphite** palette. Preferences apply
immediately and stay on this desktop across reload and reconnect; System follows
the OS. Escape closes the dialog and restores focus. Appearance never changes a
connection, research record or execution permission. At the 900px minimum width,
detail panes stack and actions wrap; long sidebar content and dialogs can scroll.

To include coordinator context, open **Experiments** or **Plans & decisions**,
choose **Include experiment in coordinator context** or **Include plan in
coordinator context**, then return to **Conversation**. Recording context does
not grant authority or request execution.

1. **Connect** to the running local service; the disconnected guide remains visible
   if it is unavailable.
2. Choose **New project** (or **Create your first project**), enter a project name,
   and choose **Create project**; otherwise select an existing project. Then in
    **Experiments** → **Goal-to-decision experiments**, choose **New experiment**, enter its goal,
   success criterion, protocol and baseline/intervention details with real
   method/input digests, then choose **Record design**. This records a design
   only—not approval, a grant, a dispatch, or a result.
3. **Execution is a separate operator handoff.** The exact task revision, plan,
   input snapshot, grant, configured target and worker must be authorized and
   prepared through the control API/operator workflow before admission and dispatch.
   The desktop controls do not create those authorities or start a job. Follow the
   bounded [desktop execution procedure](../desktop/EXECUTION.md); do not dispatch
   without its prerequisites and an operator-issued grant.
4. In **Experiments**, once a run exists, select the experiment to inspect its measurements, attempts
   and artifact inventory. For quarantined output, choose **Review quarantine
   retention** → **Load exact output metadata**, inspect it, then submit the human
    decision with **Record human retain-quarantined review**. Retrieval separately
    requires **Record custody release** → select **Release researcher retrieval**
    → **Record custody action**. Neither decision classifies data or accepts
    scientific results.
5. For an already released output, in **Experiments** choose **Input and artifact review** → **Inspect
   released artifact**, enter its released manifest and artifact IDs from the
   selected experiment's inventory, then **Load released preview**. **Save exact
   released bytes** opens the artifact-save path.
   **Export reproduction bundle record** creates a control-plane record, not a
   filesystem bundle. To save the full experiment-chain JSON, use the experiment
   view's experiment export action: it reads `GET /experiments/{id}/export` through the
   control connection and saves the bounded JSON with a native save dialog to a new
   filename (existing files are never replaced). It is a record of what is stored,
   not a verdict or scientific validity, and a `409` (collection or size bound
   exceeded) is shown rather than a truncated file.
6. To export a separate study ledger, open **Research ledger** → **New study**,
   enter purpose and protocol, choose exploratory/confirmatory mode, then choose
   **Create study**. Select it and choose **Save study ledger JSON**. This exports
   the ledger, not the experiment design or execution-result artifact. Reconnect
   and reselect the project/experiment to refresh durable records; reconnect does
   not replay commands.

Use the design's question and criterion when reviewing the measurements: record
whether to continue, revise or reject the intervention, and link the evidence in
the research ledger. A failed process is not a negative scientific finding; missing
or incomparable measurements leave the comparison inconclusive. Human conclusions
and corrections are records, not automatic validation by an agent.

To leave, close the desktop. For this local setup, stop your own `tessera serve`
process when finished and restart it with the same state directory on return; do
not initialize again. Closing the app or stopping the control service is **not**
an execution-stop procedure. If an attempt is active, use the separate operator
workflow and retain confirmed termination/reconciliation evidence before treating
it as stopped. Reconnect and reselect the investigation to inspect its history
without rerunning it.

To follow a project from a terminal, find its id and read its status:

```sh
curl -s -H @.tessera/owner.header http://127.0.0.1:8765/projects
uv run --locked tessera status --project-id PROJECT --owner-header .tessera/owner.header
```

The [CLI reference](cli-reference.md) covers the other commands.

## Next steps

**Walkthroughs, from start to cleanup:**

- [Your first autonomous agent with Owner Inbox guardrails in 10 minutes](first-agent-with-owner-inbox.md), without a model key.
- [Connecting an external MCP tool safely with scoped grants](connect-external-mcp-tool.md). Agents can
  use only servers that need no credential.

**Or go deeper:**

- **Run staged work:** write a [campaign](campaigns.md) spec, approve it once and let the platform run
  its stages. `tessera campaign status` [explains its state](campaign-status.md) in plain words.
- **Work with an agent:** connect your own MCP client with the [supervised loop](supervised-loop.md), or
  let Tessera run one with [hosted agents](hosted-agents.md) and its
  [setup guide](agent-onboarding.md).
- **Choose how much you decide:** keep the project hands-on, or sign a
  [delegation](delegated-approver.md) and choose an [involvement level](involvement-levels.md). With no
  level set, a usable delegation already makes it `escalation`; set `hands_on` before you sign if you
  want to keep deciding everything. Whatever the delegation does not cover comes to your
  [owner inbox](owner-inbox.md). Hosted runs are told the
  [level that applies to them](involvement-levels.md#which-level-applies), which allows nothing by
  itself: the control plane applies the level to each delegated decision.
- **Use your phone:** reach [Remote Web](web-interface.md#reach-it-from-a-phone) or the
  [mobile app](mobile-app.md) over Tailscale, without a public port. Follow the
  [remote operations guide](use-cases/mobile-and-remote-operations.md).
- **Keep context between agent runs:** [agent memory](agent-memory.md) covers facts, handoffs and search.
- **Review third-party tools:** register and check MCP servers in the
  [connector hub](mcp-connector-hub.md) ([screens](mcp-connectors-ui.md)). Agents can use only servers that need no
  credential.
- **Call the API or MCP tools:** follow the [API and MCP quickstart](api-mcp-quickstart.md).
- **Bring in data or a domain:** see [research data](research-data.md) and the optional
  [Trading module](trading-module-v1.md). Trading is research and
  [paper simulation](trading-paper-execution.md) only and always refuses `live`; check an instance with the
  [operator guide](trading-operator-guide.md).
- **Change Tessera itself:** see [CONTRIBUTING.md](../CONTRIBUTING.md) for setup and checks.

## Troubleshooting and limits

For an error printed by a `tessera` command, look it up in the
[CLI troubleshooting table](cli-reference.md#troubleshooting).

- **Service unavailable / Connect fails:** confirm `tessera serve` is still running
  and the endpoint uses the same port. If `serve` reports `address already in use`,
  stop only a process you own or choose a free port in both the serve command and
  Connect dialog.
- **`serve` finds no control database:** `--state-dir` is not the directory `init`
  created. Relative paths such as `.tessera` depend on the directory you run from.
- **Worked before you updated Tessera, not after:** run
  `curl http://127.0.0.1:8765/health/ready`. `"reason":"schema_mismatch"` means the state directory
  has an older database schema (`/health` still says `ok`). Stop the service, keep a private copy of
  the whole state directory, run `uv run --locked tessera migrate --state-dir .tessera`, then start
  the service again. `tessera backup` refuses an older schema, so
  [back up](recovery.md#control-plane-backup-and-restore) before you update.
- **Credential rejected:** reselect the owner-controlled header for this service
  through the native picker. Do not paste a token, use a provider key, or loosen
  permissions. Authentication errors do not authorize a new grant.
- **Initialization refuses:** if you already initialized this directory, skip `init`
  and run `serve` with it. Use a different, new state directory only if you
  intend to create a separate local service. Never rerun `init` over existing
  research state.
- **Desktop install rejects Node:** the declared requirement is Node 22.12.0 or
  newer. Check `node --version`; launching Electron on an older host does not
  validate the npm installation prerequisite.
- **Kubernetes namespace warning:** Kubernetes setup is optional for this local
  quickstart. The warning does not install or configure a control plane.
- **Stale save or offline screen:** reconnect and review the selected project and
  current records before retrying a user action; do not assume a save or dispatch
  occurred from a quiet/stale screen.

Earlier evaluation inspected an operator-authorized CPU result. The current UI
gallery instead uses controlled test records with a real isolated local backend:
no experiment execution or model calls. Selectors/save destinations are simulated;
the captures do not establish native dialogs or scientific validity.
Execution, experiment-chain JSON, study-ledger JSON and reproduction-bundle records are distinct exports.

Production identity, live agent research results, independent-host operation and
scientific acceptance remain separate. See [capabilities and limits](implemented-capabilities.md)
and [recovery](recovery.md) before operating valuable state.
