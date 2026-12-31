# The Trading workspace in the desktop, web and mobile clients

The Trading workspace shows the optional Trading module of one Tessera instance. The
[desktop app](https://github.com/blankenshipz/tessera/blob/main/desktop/README.md#trading) and the
[web interface](web-interface.md) (Remote Web) serve the same workspace. The
[mobile app](mobile-app.md) has its own read-only screens for the same records, and its inbox offers the
Trading data decisions that wait for you.

**Trading is for research and paper simulation only.** It has no broker connection, and no client has
a control that places an order. The routes behind the overview, preview and inspection views are
described in [Trading API, MCP tools and commands](trading-api-and-mcp.md).

## Open it

Trading belongs to the instance, not to a project, so no project has to be selected.

| Client | Where |
|---|---|
| Desktop | **Trading** in the **Server** group of the sidebar, on any connection |
| Remote Web | The same. On a small screen, open **Menu** first |
| Mobile | **More**, then **Trading** |

The account needs permission to read research data: a person of the instance, or an agent credential
with the `data:read` scope.

## Posture and kill switch

Every client always shows **Research only**, **Paper only** and **No broker connection**.

The kill switch governs simulated paper actions. There are no live orders for it to stop. The clients
show its state and cannot change it:

| Shown | Meaning |
|---|---|
| **Not reported here** | No instance setting names a switch, so its state is not known here. The summary route always answers this. It does not mean that trading is safe. |
| **Engaged**, **Not engaged** | The state that was reported. |
| **Not known** | The state could not be read. |

To check a switch, the operator runs
[`tessera trading summary --operator-config`](trading-api-and-mcp.md#summary) on the server.

## Is Trading ready?

The clients tell these states apart by the server's answer. None of them ends the session or
disconnects the client.

| Shown | Server's answer | What to do |
|---|---|---|
| **Ready** | 200, with market data set up and a locked Trading plan | Nothing. |
| **Setup needed** | 200, but market data or a locked plan is missing | Follow the next steps of the **Trading setup** card. |
| **Not installed** | 404 without a code | The Trading module is not installed on this instance. The operator can [install it](trading-module-v1.md). If it is installed, restart the control server: routes are mounted at start. |
| **Not enabled** | 409 `trading_module_disabled` | The module is installed but switched off. The owner can [enable it](research-modules.md). |
| **No permission** | 403 | Connect with an account that may read research data. |

The **Trading setup** card lists the module, market data, the Trading plan and the kill switch, each with
its state and, if something is missing, the next step. Market data counts as set up when the
[research data](research-data.md) configuration is usable and lists at least one Trading source. The kill
switch is optional and does not affect **Ready**. Without a selected plan the module runs in **data-only
mode**: data can be loaded, but nothing that needs a plan can run.

While market data is not set up, or its settings are invalid, one explanation replaces every market data
view (security master, proposals, lookup and vendor archive). Choose **Check again** after the setup.

Desktop and Remote Web decide this from the summary. Mobile asks for the summary and the security
master status together. If only one answers, the screen says why the other part is missing, and Trading is
**Ready** only if the summary says so.

A single view can still be refused while Trading is ready, for example because its package is not
installed. That view then shows the reason, and the others keep working.

## The four areas

### Overview

From `GET /trading/summary`: the Trading setup, the kill switch, the posture, open issues, vendor
data freshness and the installed Trading packages. The package list is closed at first on a small screen. Freshness is the age of the newest manifest file, not of the data in it.

### Dry-run preview

From `GET /trading/preview`: the book workflow on a named synthetic scenario, with target weights, risk,
turnover, cost and the limits that applied. Choose **Baseline**, **Tight limits**, **High cost**,
**Stale inputs** or **Price shock**, then page through the names. It makes no order and stores nothing.

### Inspection and diagnostics

From `GET /trading/inspect/*`. Each view has its own button and its own pages.

| Group | Views | Evidence |
|---|---|---|
| Diagnostics | Pre-registration, Timing IC, Persistence | Synthetic data |
| Evaluation | Evaluation, Stress, Parity, Shift benchmark | Synthetic data |
| Paper tournament | Paper seasons, Season rankings | Paper record |

To see rankings, load **Paper seasons**, then choose a season. Synthetic results say nothing about a real
strategy, and rankings decide nothing. The first read of a study can take several seconds.

### Data and proposals

The [security master](trading-security-master.md) and the vendor archive:

- **Status, audit, policies and review queue** of the security master.
- **Proposals** for builds, final-return policies and review resolutions.
- **Universe and securities:** what was listed on a date, which security held a ticker, and one
  security's record and final return.
- **Vendor archive status.** The server hashes every file that the archive's manifests list, so this
  runs only when you ask for it.

On desktop and Remote Web, the instance owner can also decide:

- **Bound to a digest.** A decision on a proposal names the exact digest on screen and needs a
  confirmation. If the stored record differs, the server refuses it. Resolving a review item directly
  names the item instead, and needs a rationale. It is offered only on the current review queue, not on
  a queue read as known at an earlier time.
- **Safe to repeat.** Each decision has its own command identifier, so sending the same unanswered
  decision again does not record it twice.
- **Held after a restore.** While control state is held after a restore, the server refuses every
  decision with `restore_hold`. Reads still work.
- **One build at a time.** A second build is refused with `build_in_progress`.

If an outcome is unknown, read the proposal again before you repeat anything. The full rules are in
[Trading data decisions](trading-data-decisions.md).

The Trading screens of the mobile app only read. Decisions on proposals that wait for you are made in its
[inbox](owner-inbox.md); a review item is resolved on desktop or Remote Web.

## Differences between the clients

| | Desktop | Remote Web | Mobile |
|---|---|---|---|
| Overview, preview, inspection | Yes | Yes | Yes |
| Security master, proposals and archive | Read and decide | Read and decide | Read; decide waiting proposals in the inbox |
| Audit and review as known at an earlier time | Yes | Yes | No; current state only |
| Longest wait for vendor archive status | 120 seconds | About 15 seconds | 120 seconds |
| Longest wait for a build | 120 seconds | About 15 seconds | Not offered |
| Longest wait for other reads | 15 seconds | About 15 seconds | 15 seconds |

The Remote Web limit is that of its server, which stops waiting for the control plane after about 15
seconds. Check a large archive and run a long build from the desktop or the command line.

A build that outlasts the wait continues on the server, and its outcome shows as unknown in the client.
Read the proposal again; do not start another build.

No client reads Trading on a timer. On desktop and Remote Web choose **Refresh**. On mobile, pull to
refresh or use the button of the view.

## Troubleshooting

| What you see | What to do |
|---|---|
| "The package that serves this view is not installed on this instance." | Install the package that provides the view, or use the other views. |
| "That date is inside a window the locked plan seals, so the read was refused." | This is intended. Choose a date outside the sealed window. |
| "Market data is not set up yet" or "No security master source is set up yet" | The server's owner completes the [research data](research-data.md) configuration. |
| "Another archive status read is running. Try again later." | Wait for it to finish. The server runs one at a time. |
| A study does not answer in time | Load it again. The server keeps a finished study, so a later read is faster. |
| Vendor archive status never finishes in Remote Web | Use the desktop, the mobile app or the command line. |

## See also

- [Trading API, MCP tools and commands](trading-api-and-mcp.md): the same reads for programs.
- [Trading operator guide](trading-operator-guide.md): status, doctor and readiness checks.
- [Trading module v1](trading-module-v1.md): the module itself and its limits.
