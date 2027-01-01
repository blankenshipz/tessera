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

Trading is set up once for the instance, so its server entry needs no project. A project that uses the
Trading module also lists Trading in its own workspace.

| Client | For the server | In a project that uses Trading |
|---|---|---|
| Desktop | **Trading** and **Shared data** in the **Server** group of the sidebar | **Trading** in the **Workspace** group |
| Remote Web | The same. On a small screen, open **Menu** first | The same |
| Mobile | **More**, then **Trading** | The **Trading** tile in the project's workspace |

Both entries show the same records of the instance, and both are listed only while the module is installed
and enabled on the server. On Desktop and Remote Web the project's entry shows only the overview, preview
and inspection. The **Data & proposals** tab is hidden and cannot be opened there; a note says that shared
market data and data decisions are managed under **Server > Shared data**.

To use Trading in a project, check it under **Domain modules** when you create the project, or add it
later with **Domain modules** in the project. See
[how to choose a project's modules](research-modules.md#in-the-desktop-web-and-mobile-clients).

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
| **Setup needed** | 200, but no configured market data source can be used, or a locked plan is missing | Follow the next steps of the **Trading setup** card. |
| **Not installed** | 404 without a code | The Trading module is not installed on this instance. The operator can [install it](trading-module-v1.md). If it is installed, restart the control server: routes are mounted at start. |
| **Not enabled** | 409 `trading_module_disabled` | The module is installed but switched off. The owner can [enable it](research-modules.md). |
| **No permission** | 403 | Connect with an account that may read research data. |

The **Trading setup** card lists the module, market data, the Trading plan and the kill switch, each with
its state and, if something is missing, the next step. Market data counts as set up when the
[research data](research-data.md) configuration is usable and at least one Trading source it lists can be
used. A source cannot be used when its package is not installed, or when it has a custody problem, such as
a data class that does not match its licence. If that is true of every listed source, the clients show
**Setup needed**, and the **Market data** item says **No usable source** and names each blocker and its
source.

The kill switch is optional and does not affect **Ready**. Without a selected plan the module runs in
**data-only mode**: data can be loaded, but nothing that needs a plan can run.

While the server has no research data configuration, or its settings are invalid, one explanation replaces
every market data view (security master, proposals, lookup and vendor archive). Choose **Check again**
after the setup.

Desktop and Remote Web decide this from the summary. Mobile asks for the summary and the security
master status together. If only one answers, the screen says why the other part is missing, and Trading is
**Ready** only if the summary says so.

A single view can still be refused while Trading is ready, for example because the package that serves it
is not installed, or because it needs one source that cannot be used while another can. That view then
shows the reason, and the others keep working.

## The four areas

### Overview

From `GET /trading/summary`: the Trading setup, the kill switch, the posture, open issues, vendor
data freshness and the installed Trading packages. The package list is closed at first on a small screen. Freshness is the age of the newest manifest file, not of the data in it.

#### Risk & regime guardrails

This card comes from `GET /trading/diagnostics/risk-regime`, a separate read that follows the summary when
the module answers. It changes nothing. Its first part shows that execution is paper only, the kill
switch, five limits and the walk-forward plan. A limit is shown as a percentage of equity, or as one of
these:

| Shown | Meaning |
|---|---|
| **Not configured** | Nothing on the instance sets this limit. The drawdown cap, net exposure and daily turnover always show this. |
| **Not planned** | No Trading plan is locked, so there is no walk-forward plan. |
| **Owner only** | The value is in the locked plan, and this card shows it only to the instance owner. The owner sees it on [every client](trading-api-and-mcp.md#owner-only-fields). |
| **Unreadable** | The locked plan could not be read. |
| **Not recorded** | The server gave no value. It is never shown as 0. |

**Planned gross exposure** is the target in the locked plan, not a separate maximum that something enforces.

**Latest paper run** shows the season, the sessions scored of those scheduled, void sessions, the scored
period, and the drawdown with its cap and headroom. **Worst drawdown check** names the contestant with the
least headroom, by each contestant's latest check, and says how many contestants were checked. **Cap
breached** marks a drawdown at or above that check's own cap. The drawdown rows normally say **Not recorded**,
because they appear only when a `fast_triggers` monitor result was recorded in the season ledger. **Regimes covered** always says **Not recorded**, because paper seasons record sessions, not market
regimes. A note says when some paper seasons could not be read or checked, because one of them could be newer.

Without a usable paper run, one message replaces all of these figures. It says that no paper run is recorded
yet, that market data is not set up or its settings cannot be used, that a package is missing, or that the
record was refused.

If the card itself cannot be read, a message takes its place and the rest of the overview stays. The fields
are described in [Risk and regime diagnostics](trading-api-and-mcp.md#risk-and-regime-diagnostics).

#### Promotion readiness

This card is directly below the guardrails and comes from `GET /trading/diagnostics/promotion-readiness`. It is
read-only, and **it approves nothing**: it always says that live execution is disabled and that no live
approval exists.

It starts with one of these, followed by the exact reasons:

| Shown | Meaning |
|---|---|
| **Eligible on the paper record** | At least one contestant passes every gate, and nothing else blocks promotion or is unknown. |
| **Blocked** | A reason stops promotion, for example data-only mode, no paper season, or a failed gate for every contestant. |
| **Not determined** | Something needed was not recorded or could not be read. |

**Mode** is **Data only, without a Trading plan**, **Paper, with a locked Trading plan**, or **Not determined** when the server's
configuration does not say.

**Latest paper season** shows the season, the sessions scored, whether its gate card names a primary
comparison, and the contestants. Each contestant names the gates it failed or that have no usable record. Open
it to see all six gates. **Not recorded** is never a pass. Drawdown, stop-monitor and planned-test results are
normally **Not recorded**, because scoring a season does not record them. At most 25 contestants are listed.

A gate read from a drawdown, stop-monitor or planned-test result ends with **Result recorded** and the time the
server recorded it. A result that would pass is **Not determined** once a later session is scored, until a newer
result is recorded. A result that observed nothing, or that does not say how much it observed, is never a pass.

If a refresh fails for a reason that may pass, such as a lost connection, the last answer stays with the note
**The record below may be out of date.** This is also so when no Trading read answers. Any other failure
removes the last answer, also after **Try again** on mobile, and the rest of the overview stays. When Trading is
disabled, not installed or not permitted, or after you sign out, the card is removed. The fields are described in
[Promotion readiness](trading-api-and-mcp.md#promotion-readiness).

#### Recent paper activity

This card is directly below the promotion readiness and comes from `GET /trading/diagnostics/paper-activity`.
It is read-only and shows what was last recorded in the latest paper season:

- the season, its contestants, the sessions scored of those scheduled, void sessions, and the entries that were
  recorded before the cutoff or missed it. Only missed cutoffs that the season ledger recorded are counted. A
  late forecast that `tessera trading strategy paper day` refused leaves no record, so more cutoffs may have
  been missed than the card shows;
- **Latest records**: the newest 10 records of the season ledger, each with what happened, its session, its
  contestant and when it was recorded. **None** means that the record is not about one session or contestant;
- **Latest sessions**: up to 5 sessions that have a record, as **Scored**, **Void** or **Not scored**.

An entry is a forecast recorded for a session, not an order or a fill. The card reads only the season ledger,
which has no orders or fills. The simulated orders and fills of a paper day are written to separate `paper-days`
files, which the card does not read. **Not recorded** means that the server gave no value; it is never shown
as 0. Notes say when there are more records or sessions, and when a newer season could exist.

Without a usable paper season, one message replaces all of this, as in **Latest paper run** above. After a failed
refresh, the card stays or is removed by the same rules as the promotion readiness: a failure that may pass, such
as a lost connection, a timeout or a server error, keeps the last answer with the note **The record below may be
out of date.** A definite refusal removes it. The fields are described in
[Recent paper activity](trading-api-and-mcp.md#recent-paper-activity).

#### Risk & guardrails

This card is directly below the recent paper activity and comes from `GET /trading/diagnostics/risk-limits`. It
is read-only and shows what is in force now:

- **Mode**: **Data only, without a Trading plan**, **Paper, with a locked Trading plan**, or **Not determined**;
- that execution is paper only and live execution is disabled;
- the kill switch and the five limits, in the same words as in **Risk & regime guardrails** above;
- **Locked plan** and **Plan digest**: the experiment and the content digest of the locked Trading plan. Only the
  instance owner sees them. Otherwise **Locked plan** says **Not configured**, **Owner only**, **Unreadable** or
  **Not recorded**;
- **Notices**, or **None**. **Blocks** name what is refused and why, **Warnings** what is wrong or cannot be
  checked, and **Information** what is not set.

A limit without a value is named by its state and is never shown as 0. After a failed refresh, the card stays or
is removed by the same rules as the promotion readiness: a failure that may pass, such as a lost connection, a
timeout or a server error, keeps the last answer with the note **The record below may be out of date.** A definite
refusal removes it. The fields are described in [Active risk limits](trading-api-and-mcp.md#active-risk-limits).

#### Policy & change history

This card is directly below the risk and guardrails and comes from `GET /trading/diagnostics/policy-history`. It is
read-only and shows the Trading policy in force and what was changed:

- **Mode** and the **Kill switch**, in the same words as in **Risk & guardrails** above. When the kill switch was
  changed is not stored, so the card shows only its state now;
- **Active plan** and **Plan digest**: the experiment and the content digest of the locked Trading plan. For anyone
  but the instance owner, **Active plan** says **Shown to the owner only** when a plan is locked;
- **Module**: whether the module is enabled, with its revision, its version and when it was last updated;
- **Recent changes**: up to 20 changes, newest first, each with when it happened, what changed, its status and which
  kind of account acted. The kind of account does not show that a person acted. The owner also sees the account's
  identifier, and a **Plan** column when a change names a plan.

A change is **Proposed, not decided yet**, **Approved**, **Locked**, **Rejected**, **Withdrawn** or **Superseded**. A
note says when there are more changes than are shown.

Some accounts see less, and one message replaces the list when there is nothing to show:

| Shown | Meaning |
|---|---|
| "Changes of Trading plans are shown to the owner only." | The list has only changes of the module. |
| "No policy or configuration changes are recorded yet." | Nothing is stored. Anyone but the owner reads "No module changes are recorded yet." |
| "This account may not read module changes, so none are shown." | The account may not read modules. **Module** says **Not shown to this account**. |
| "The stored changes could not be read." | The server could not read its records. **Module** says **Unreadable**. |

After a failed refresh, the card stays or is removed by the same rules as the promotion readiness: a failure that may
pass, such as a lost connection, a timeout or a server error, keeps the last answer with the note **The record below
may be out of date.** A definite refusal removes it. An answer that contradicts itself is not shown. The fields are
described in [Policy and change history](trading-api-and-mcp.md#policy-and-change-history).

#### Paper positions & exposure

This card is directly below the policy and change history and comes from `GET /trading/diagnostics/exposure`. It is
read-only and marked **Paper only**. It shows the simulated book of each contestant in the latest paper season, as its
newest completed paper day left it. Each book opens separately; a single one is open from the start:

- the mode, that live execution is disabled, the season, when it was last recorded, and its contestants;
- for each contestant, the session that decided and the one whose marks are used, the number of open positions,
  **Gross exposure**, **Net exposure**, **Cash** and **Equity**;
- **Max gross exposure** and **Max position weight**: the guard limits that the day ran with, what is used and the
  headroom. For anyone but the instance owner they say **Owner only**. The owner also sees the record's digest;
- the open positions, at most 50 for each book and the largest first, with symbol, side, quantity, mark and notional.

**Quantities are in adjusted-tape units, not shares, and marks are recorded values of the adjusted price tape, not
prices in dollars and not current.** Notional, exposure, cash and equity are amounts. A figure that was not recorded is
**Unavailable**, never 0. A paper day stores no cost basis, so **Cost basis** is always **Unavailable**. Contestants
have separate books, so the card never adds them up.

| Shown for a contestant | Meaning |
|---|---|
| "No open paper positions" | The newest completed paper day left an empty book. |
| "No paper days" | No completed paper day is recorded for the contestant yet. |
| "Damaged record" | The newest paper day cannot be used, and the card says why. No earlier day is shown in its place. |

Notes say when the prices are synthetic, when more positions or contestants exist than are shown, when a mark is
missing, when a later paper day was started but is not finished, and when a newer season could exist. Without a usable
paper season, one message replaces the books, as in **Latest paper run** above. After a failed refresh, the card stays
or is removed by the same rules as the promotion readiness. An answer that contradicts itself, or does not say that it
is paper with live execution disabled, is not shown. The fields are described in
[Paper positions and exposure](trading-api-and-mcp.md#paper-positions-and-exposure).

#### Paper order & execution health

This card is directly below the paper positions and exposure and comes from `GET /trading/diagnostics/order-health`. It
is read-only and marked **Paper only**. It shows how the simulated orders of each contestant in the latest paper season
went. Each contestant opens separately; a single one is open from the start:

- the mode, that live execution is disabled, the season, when it was last recorded, and its contestants;
- for each contestant, the paper days read, those without orders, the last session and the last fill session;
- **Submitted**, **Filled**, **Partially filled**, **Unfilled**, **Buys** and **Sells**, counted over the days read;
- the days whose plan the guard trimmed, and the guard's interventions;
- the abandoned days, with the session and reason of the newest 5. For anyone but the instance owner the reason says
  **Owner only**. The owner also sees the digest of the newest paper day's record.

**No order was sent anywhere**, so the card does not show how a real order would fill. **Skipped**, **Blocked** and
**Rejected** always say **Not recorded**, because a paper day does not record such orders. Another figure without a
value is **Unavailable**, never 0. **Abandoned days** says **Not read** when there are some and none was read. Latency is not recorded. The card never adds contestants up.

| Shown for a contestant | Meaning |
|---|---|
| "No paper orders recorded" | Paper days are recorded, but the days read have no order. |
| "No paper days" | No completed paper day is recorded for the contestant yet. Abandoned days are still listed. |
| "Paper days not read" | The contestant has completed paper days, but one answer reads a limited amount of data and none of them fitted. No count is shown. |
| "Damaged record" | A file cannot be used. The card names its session, when it is known, and says why. No count is shown. |

Notes say when prices are synthetic, when older days, more abandoned days or more contestants exist than are shown,
when a later paper day was started but is not finished, and when a newer season could exist. Without a usable paper
season, one message replaces the contestants. A failed refresh and an answer that cannot be used are handled as for the
paper positions and exposure. The fields are described in
[Paper order and execution health](trading-api-and-mcp.md#paper-order-and-execution-health).

#### Paper performance & drawdown

This card is directly below the paper order and execution health and comes from `GET /trading/diagnostics/performance`.
It is read-only and marked **Paper only**. It shows how the simulated book of each contestant in the latest paper season
has done since it started. Each contestant opens separately; a single one is open from the start:

- the mode, that live execution is disabled, the season, when it was last recorded, and its contestants;
- for each contestant, the number of completed paper days, the last session and the one whose marks are used;
- **Starting equity** and **Latest equity**, which are simulated amounts;
- **Cumulative return**, from the starting to the latest equity, and **Maximum drawdown**, the size of the largest fall
  from an earlier peak. Both are percentages;
- **Winning days**, **Losing days** and **Flat days**, each day compared with the one before. The owner also sees the
  digest of the newest paper day's record.

**The results are simulated, never live**, and marks are recorded values of the adjusted price tape, not prices in
dollars and not current. The return, the drawdown and the counts of days need every completed paper day. If not all of
them were read, these say **Not shown**, never 0, and a note says why. An equity without a value is **Not recorded**.
The card never adds contestants up.

| Shown for a contestant | Meaning |
|---|---|
| "Return not shown" | Only the newest paper day was read, so only the equities are shown. |
| "No paper days" | No completed paper day is recorded for the contestant yet. |
| "Paper days not read" | The contestant has completed paper days, but one answer reads a limited amount of data and none of them fitted. No figure is shown. |
| "Paper day missing" | The season's ledger has a forecast for a session after the newest completed paper day, but there is no file for that day: it was removed, or the day was not run as a paper day. The latest equity is not known, so no figure is shown. |
| "Damaged record" | A file cannot be used, or a day file before a later one is missing. The card names the session, when it is known, and says why. No figure is shown. |

Notes say when prices are synthetic, when more contestants exist than are shown, when a later paper day was started but
is not finished, and when a newer season could exist. Without a usable paper season, one message replaces the
contestants. A failed refresh and an answer that cannot be used are handled as for the paper positions and exposure. The
fields are described in [Paper performance and drawdown](trading-api-and-mcp.md#paper-performance-and-drawdown).

#### Paper contestants & promotion readiness

This card is directly below the paper performance and drawdown and comes from `GET /trading/diagnostics/contestants`. It
is read-only and marked **Paper only**. It shows where each contestant of the latest paper season stands, in the order
they joined. Each contestant opens separately; a single one is open from the start:

- the mode, that live execution and live promotion are disabled, and the promotion readiness of the season with the
  server's own summary and reasons;
- the season, when it was last recorded, its contestants, and how many of them are eligible, blocked or not determined;
- for each contestant, its status and the number of completed, abandoned, pending and missing paper days;
- the latest completed session, the latest ledger entry with the time the ledger recorded it, and how many paper-day
  files were verified;
- the promotion posture, the number of gates passed, and the reasons. The owner also sees the digest of the newest
  completed paper day's record.

**The card promotes, approves and orders nothing, and has no control that does.** The promotion posture is a statement
about the paper record: **Eligible on paper record**, **Blocked** or **Not determined**, by the same gates as
[Promotion readiness](#promotion-readiness) above.

| Shown for a contestant | Meaning |
|---|---|
| "Active" | The latest paper day is completed. |
| "Waiting on paper day" | The latest paper day was started but is not finished, or there is no paper day yet. |
| "Paper day missing" | The season's ledger has a forecast for a session after the newest completed paper day, but there is no file for that day: it was removed, or the day was not run as a paper day. |
| "Damaged record" | A file cannot be used, or a day file before a later one is missing. The card names the session, when it is known, and says why. |
| "Abandoned" | The operator gave up the latest paper day. |
| "Paper days not read" | One answer reads a limited amount of data and not even the latest file fitted. The counts are still shown, but the condition of the files is not known. |

The counts of a damaged record are **Not shown**, never 0, because its files cannot be relied on. A session or time
without a value is **Not recorded**.

**The status and the promotion posture can differ.** The gates are judged by the season ledger only, so a contestant with
a damaged record can still be **Eligible on paper record**. The card shows both, and a note says so.

Notes say when not every paper-day file was verified, when more contestants exist than are shown, and when a newer season
could exist. Without a usable paper season, one message replaces the contestants. A failed refresh and an answer that
cannot be used are handled as for the paper positions and exposure: a failure that may pass, such as HTTP 408, keeps the
last answer, marked as possibly out of date, and a refusal removes it. On mobile, a read that is cancelled because the app
goes to the background keeps what was read. The fields are described in
[Paper contestants and promotion readiness](trading-api-and-mcp.md#paper-contestants-and-promotion-readiness).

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

The [security master](trading-security-master.md) and the vendor archive. On Desktop and Remote Web, open
this area from the **Server** group; Trading opened from a project does not show it.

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

## The module's config

The config of the Trading module names the locked plan, so only the instance owner sees all of it. This concerns
the **Modules** page, which is outside the Trading workspace, and module proposals in the inbox. For an enrolled
person or any other identity, the clients say "visible to the owner only" instead of showing an empty config.

| | Desktop and Remote Web | Mobile |
|---|---|---|
| Module and its proposals | Status, versions and digests as before; the withheld config is named as such | The same |
| Propose to enable | Keeps the stored config | Not offered |
| Propose a new config or re-pin the version | Not offered while the config is withheld | Not offered |
| Propose to disable | As before | Not offered |

This covers the config and module proposals only. Gate scores, holdout claims and proposed plan versions in the inbox
have [a similar rule](trading-read-surfaces.md#private-plan-references). Some other records, such as campaign specs, can
[still show the plan reference](trading-api-and-mcp.md#what-the-module-config-rule-does-not-cover).

A client older than this rule still gets only the reduced config, but may show it as an empty one. The routes
and the exact rule are in [owner-only module config](trading-api-and-mcp.md#owner-only-module-config).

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
| Trading is under **Server** or **More**, but not in your project | The project does not use the module. Add it with **Domain modules** in the project. |
| "The package that serves this view is not installed on this instance." | Install the package that provides the view, or use the other views. |
| "That date is inside a window the locked plan seals, so the read was refused." | This is intended. Choose a date outside the sealed window. |
| "Market data is not set up yet" or "No security master source is set up yet" | The server's owner completes the [research data](research-data.md) configuration. |
| "No usable source" under **Market data** | The item names what blocks each source. The server's owner installs the missing package or corrects the source in the [research data](research-data.md) configuration. |
| "Risk and regime guardrails are unavailable: this server does not provide them." | The control server is older than the client. Its operator can upgrade it; the other views keep working. |
| "Promotion readiness is unavailable: this server does not provide it." | The same: the control server is older than the client. |
| "Recent paper activity is unavailable: this server does not provide it." | The same: the control server is older than the client. |
| "Risk & guardrails are unavailable: this server does not provide them." | The same: the control server is older than the client. |
| "Policy & change history is unavailable: this server does not provide it." | The same: the control server is older than the client. |
| "Policy & change history is unavailable." and that the module is not enabled | The owner enables the Trading module on the server. |
| "Policy & change history is unavailable. The control plane did not return a usable record." On mobile: "The control plane did not return a matching policy history record." | The answer could not be used. Refresh; if it stays, check that the server and the client have matching versions. |
| "Paper positions & exposure are unavailable: this server does not provide them." | The same: the control server is older than the client. |
| "Paper positions & exposure are unavailable." and that the module is not enabled | The owner enables the Trading module on the server. |
| "Paper positions & exposure are unavailable. The control plane did not return a usable record." On mobile: "The control plane did not return a matching paper exposure record." | The answer could not be used. Refresh; if it stays, check that the server and the client have matching versions. |
| "Paper order & execution health is unavailable: this server does not provide it." | The same: the control server is older than the client. |
| "Paper order & execution health is unavailable." and that the module is not enabled | The owner enables the Trading module on the server. |
| "Paper order & execution health is unavailable. The control plane did not return a usable record." On mobile: "The control plane did not return a matching paper order health record." | The answer could not be used. Refresh; if it stays, check that the server and the client have matching versions. |
| "Paper performance & drawdown are unavailable: this server does not provide them." | The same: the control server is older than the client. |
| "Paper performance & drawdown are unavailable." and that the module is not enabled | The owner enables the Trading module on the server. |
| "Paper performance & drawdown are unavailable. The control plane did not return a usable record." On mobile: "The control plane did not return a matching paper performance record." | The answer could not be used. Refresh; if it stays, check that the server and the client have matching versions. |
| "Paper contestants & promotion readiness are unavailable: this server does not provide them." | The same: the control server is older than the client. |
| "Paper contestants & promotion readiness are unavailable." and that the module is not enabled | The owner enables the Trading module on the server. |
| "Paper contestants & promotion readiness are unavailable. The control plane did not return a usable record." On mobile: "The control plane did not return a matching paper contestants record." | The answer could not be used. Refresh; if it stays, check that the server and the client have matching versions. |
| "Another archive status read is running. Try again later." | Wait for it to finish. The server runs one at a time. |
| A study does not answer in time | Load it again. The server keeps a finished study, so a later read is faster. |
| Vendor archive status never finishes in Remote Web | Use the desktop, the mobile app or the command line. |

## See also

- [Trading API, MCP tools and commands](trading-api-and-mcp.md): the same reads for programs.
- [Trading operator guide](trading-operator-guide.md): status, doctor and readiness checks.
- [Trading module v1](trading-module-v1.md): the module itself and its limits.
