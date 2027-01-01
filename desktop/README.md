# Desktop workspace

For the newcomer local macOS setup and supported screen sequence, see the
[Tessera alpha quickstart](../docs/quickstart.md).

For the normal native **new plan → new execution** path and its explicit human
operator/worker API boundaries, see [EXECUTION.md](EXECUTION.md). Reviewing old
attempts or a proposal-only draft is not acceptance of that path.

The **Next step** guide stays visible across connection states and
spells out connect → create/import observations → propose → approve → separately
grant/admit/dispatch → review/export → reconnect. Execution grants are
currently API-first; admission and dispatch have separate experiment controls.
Importing a study observation is not project migration. Null-spec record-only
drafts remain visible and editable; no command or input digest is invented.
Approved cards display both task and immutable plan revisions because recording
approval advances only the task revision.

The same workspace is available in a browser through the
[web interface](../docs/web-interface.md), which serves these files with a mobile layer, and on a
phone through the native [mobile app](../docs/mobile-app.md).

## Plan approval terms

A plan card lists every term its digest covers. **Network** says `none`, `OUTBOUND ALLOWED` with the
allowed hosts, or `PUBLIC DOWNLOAD ALLOWED` with each file; image build, Docker, sandbox and scratch
terms have their own lines. If the plan has a term this version cannot show, a warning names it and
approval is disabled: use an updated client, or the control-plane API (`POST /tasks/{id}/approve`).
Approving does not run an experiment, issue a grant or spend funds.

**Revise this proposal** replaces the approval basis. The form names the terms it carries over
unchanged and refuses a change it cannot express; send those with `PUT /tasks/{id}/plan`. The
[local API workflow](../docs/local-api-workflow.md) describes both requests. `plan-terms.mjs` holds these rules; the web
interface uses it directly, and `mobile/` has a port that a test compares with it.

## Navigation and appearance

The sidebar has two groups. **Workspace** holds the project's views: **Experiments**,
**Plans & decisions**, **Research ledger**, **Conversation**, **Operations**, **Inbox & involvement**,
**Campaigns & approvals** and **Hosted agents**. Select a connected project to reveal them all; the inbox
opens without one. **Server** appears on any connection: **Trading**, **Shared data** (Trading's market
data), **Modules**, **MCP Connectors**, **Operator health**, **Targets**, **Secrets**, **Audit** and
**Administration**.
Trading and Shared data are listed only where the Trading module is installed and enabled. The control
plane keeps targets, secrets, audit history and connector grants by project, so those pages ask for one.
[MCP Connectors](../docs/mcp-connectors-ui.md) is also a tab inside **Administration**. There the root owner
can register and confirm a connection that needs no sign-in; no field takes a token. The root owner can also
[grant a service connection to an agent](../docs/mcp-connectors-ui.md#grants) and revoke grants; an enrolled person can do
both only for their own personal connections.
Without a project, **Administration** opens on the plan and gate definitions (**Experiments**), which, like
**Modules**, belong to the server.
**Administration** and **Return to research** keep configuration separate from
research work. The keyboard skip link moves focus to the main workspace.

After you connect, the last project you used on that connection opens by itself, or the only project if
there is just one. With several projects and none to remember, **Choose a project** lists them. This never
replaces a project, view or dialog that you opened yourself. `last-project.mjs` holds the rule for what is
remembered.

Choose **Appearance** at the bottom of the sidebar for **System**, **Light** or
**Dark**, with **Plum**, **Lagoon** or **Graphite** workspace palettes. Changes
apply immediately and persist locally across reload and disconnect. System follows
OS appearance changes. Escape closes the dialog and returns focus to Appearance.
Only validated appearance enums and, for each connection, the ID of the last project used are stored in
renderer-local storage, the latter under the connection's address, organization and principal ID.
Credentials and research records are not. If storage is unavailable, preferences last until
reload and the dialog says so. At the 900px minimum width, detail panes stack and
actions wrap; the sidebar and long dialogs can scroll.

Keyboard and screen-reader behavior:

- Every dialog is named by its heading. Escape or its **Cancel**, **Back** or
  **Close** button closes it, and focus normally returns to the control that opened it.
  Closing a dialog also clears its error, so it does not reappear on reopening.
- When a request made from a dialog fails, the error appears at the top of that dialog,
  is announced as an alert and takes focus. If it still has focus when it clears, focus
  returns to the control you were using. The Kubernetes namespace dialogs are the
  exception: their failures are announced politely and do not take focus.
- When a request fails with no dialog open, the error above the workspace is announced
  as an alert, and focus does not move. Other messages there are announced politely.
- The connection status in the sidebar is announced politely when it changes, for
  example to offline. Actions and background checks that leave it unchanged do not
  announce it again.
- The result of a connection check appears above the workspace, never in an open dialog,
  so it does not replace that dialog's error. With no dialog open, **The connection
  ended** and a failed recovery-status read when the service comes back are announced
  as alerts. Other results, and any result while a dialog is open, are announced politely.
- **Retry now** keeps focus while it checks. When the connection is back and the button
  disappears, focus moves to **Refresh**. If the connection ended instead, focus moves
  to **Connect**.

The **Project at a glance** strip (`project-glance.mjs`) at the top of **Experiments** shows the involvement
level, domain modules, open escalations, hosted agents and external connectors of the selected project. It
only reads, and it shares the reads of the inbox, the modules and the open agents view instead of repeating
them. The agents and connections are requested only after the inbox or the level could be read, because a
refusal of those two routes ends the connection. Remote Web serves the same strip. See
[what each tile shows](../docs/web-interface.md#project-at-a-glance).

## When the connection drops

If the control plane stops answering, the workspace stays open. The sidebar says
**offline**, the last loaded records stay visible and may be stale, and changes are
disabled.

- **Automatic check.** The desktop checks again after 5 seconds, then doubles the wait
  up to 30 seconds. It waits while the window is hidden or records are loading.
  **Disconnect** or a new **Connect** stops it. Selecting a project does not stop it.
- **Recovery status.** The check continues until the recovery status has been read, both
  after an outage and when the first read after Connect fails. If **Refresh** or another
  request finds the service back first, the sidebar says **online**, the workspace says
  **Recovery status unknown**, changes stay disabled, and the next check follows within
  about 5 seconds.
- **Retry now**, next to **Disconnect**, checks immediately and starts again from
  5 seconds.
- **Back online** means that the control plane answered and its recovery status was
  read again. Records are not reloaded, so open drafts are kept. Choose **Refresh**
  when you are ready; it can clear unsaved input. If you already refreshed before this
  message, refresh again to enable actions on the reloaded records. A control plane that
  came back as a restored, held copy stays read-only.
- **The connection ended** means that the credential was refused. Connect again with a
  current one.

The check only reads. It never sends or replays a command. If a command's outcome was
reported as unknown, inspect its history before sending it again.

## Troubleshooting

Messages are quoted as the desktop shows them; `…` marks omitted text.

| What you see | What it means | What to do |
|---|---|---|
| `Control plane unavailable. Check that the service is running and the endpoint is reachable, then retry.` | No usable reply: the service is stopped, the port is wrong, TLS failed, or something else answered. | Start the service and check the endpoint, for example `http://127.0.0.1:8765`. |
| `Control plane unavailable: no response within 15 seconds. …` | The request timed out. | Check that the service is running and not overloaded, then retry. |
| `Control plane is unavailable or not ready (503). …` | The service answered, but its store is not ready, for example because of a schema mismatch. | Check the service's readiness and version. When it is ready, choose **Retry now** or connect again. |
| `offline — displayed data may be stale; consequential actions are disabled` (sidebar) | The last request did not reach a ready service. | Wait for the automatic check or choose **Retry now**. See [When the connection drops](#when-the-connection-drops). |
| `Still offline. The desktop keeps checking automatically.` | **Retry now** did not reach a ready service. | Check the service; no reconnect is needed. |
| `Back online. Refresh to reload current records.` | The service answered; the records on screen are still the old ones. | Save or copy unsaved input, then choose **Refresh**. |
| `The connection ended. Connect again with a current credential.` | A connection check found that the session had ended, usually because the credential was refused. | Choose **Connect** and select a current credential file. |
| `Control request failed (401). …` or `(403)` | The credential is expired, revoked or not allowed to do this. The desktop disconnects. | Connect again with a current, authorized credential. |
| `Control request failed (404). …` | The record does not exist or this identity cannot see it. | Choose **Refresh** and select the project again. |
| `Control request failed (409). …` | The record changed, or its state does not allow the action. Nothing stale was applied. | Choose **Refresh**, then review the current revision before trying again. |
| `Control request failed (422). …` | The service rejected a field or the execution specification. | Correct the form, then submit again. |
| `Control request failed (429). …` | Too many requests. | Wait. If you sent a command, inspect its history before sending it again. |
| `Command outcome is unknown. Reconnect to this connection and inspect its history before retrying.` | The reply to a command was lost; the command may have been applied. | When the connection is back, choose **Refresh** and inspect the history. Do not send the command again until you have. |
| `Use HTTPS, or HTTP on loopback, without credentials or a path.` | The endpoint is not allowed. | Use an `https://` origin, or a loopback one such as `http://127.0.0.1:8765`. |
| `Select a private, owner-readable regular credential header file (chmod 600).` | The credential file is too large, not a regular file, belongs to another user, or is open to others. | Check that you chose the right file and own it, then run `chmod 600` on it, for example `chmod 600 "$HOME/.local/state/tessera-alpha/owner.header"`. |
| `Select a control-plane credential header (43–4096 URL-safe token characters), not a provider key.` | The file does not hold one `Authorization: Bearer <control-token>` line. | Select the control plane's header file, not a provider key. |
| `The file could not be read or written (<code>). Check its permissions and location, then try again.` | The operating system refused a file operation. `EACCES` means no permission, `ENOENT` a missing file or folder, and `ELOOP` usually a symbolic link. | Fix the permission or location. For a credential, select the file itself, not a link to it. |
| `Recovery status unknown — changes are disabled until it has been read.` | The service answered, but its recovery status has not been read since you connected or since the last outage, or could not be read. This is not a recovery hold. | Wait for the automatic check. If the message stays, check the service, then connect again. |
| `Restored history — read-only. …` | The service runs from a restored backup that is on hold. | Inspect history only. An operator resolves the hold; see [the recovery runbook](../docs/recovery.md). |

## Campaigns, hosted agents and operator health

These three views load when opened and on **Refresh**; they do not poll for data. The
only periodic background request is the [connection check](#when-the-connection-drops).
Each view lives in its own module (`campaigns.mjs`, `agents.mjs`, `health.mjs`, sharing
`view-tools.mjs`) and uses only named IPC operations. Commands need a person's
credential and are disabled while the workspace is held or offline.

**Campaigns & approvals** lists campaigns with their stage table, results digest and
wave digest. Approve, reject and cancel re-read the campaign, show its exact spec
digest and require a confirmation. Approval sends that digest and revision.
Re-approving a campaign that is being cancelled covers cleanup only; re-approving any
other blocked campaign may resume it and spend up to its cap, and the dialog says so. The
control plane has no reject route: rejecting a campaign that was never approved is
its cancel command, bound to the revision (not the digest), with a recorded reason
that starts with `Rejected:`. The view also lists, signs and revokes approval
delegations, shows the campaigns waiting under each one, and reads what may run
unattended. The form signs budget, provider, count, program and expiry terms only.
Use the CLI or API for review, launch-plan, gate, module or experiment rules, and for
approvals that need stage pre-approvals or an unlock.

**Hosted agents** shows each agent's reported status, open questions with an answer
form, say, pause, resume and stop controls, and a log tail. The log route pages
forward, so the desktop reads up to 25 pages at a time, keeps the last 300 entries and
says when more remain. Each agent shows its effective
involvement level and, in words, its state, why it waits and what is safe to do
([details](../docs/hosted-agents.md#what-the-clients-show)). A failed refresh keeps the
older list and marks it; kept questions can be answered after a refresh. How the last run ended and waiting campaigns appear when the
control plane reports them. Recording a request does not prove that the host
acted on it. The view is for human credentials only.

**Operator health** groups alerts by area and summarizes backup, disk and credential
state. An app-wide banner names provider or worker credentials that are expiring,
expired, revoked or on the wrong version. It is checked on connect, project selection
and Refresh. The control plane serves this record only to the root owner credential, so
other identities see neither the view's data nor the banner. It offers no repair action.

## Inbox and involvement

**Inbox & involvement** (`inbox.mjs`) lists what waits for the owner and offers only the actions the
control plane allows on each item. A decision names the digest and revision on screen. Settling an
item, and raising an involvement level, need a confirmation before anything is sent. After a lost
answer the item must be read again before it can be decided. Without a project the inbox lists every
project; an involvement level needs one.

The navigation entry counts the undecided items that are not snoozed, for the selected project or for
every project while none is selected. Items marked as seen still count. The project title shows the
effective level and the same count. Both are read on connect, project selection, Refresh and after a
decision, and only for a person's credential. Without a project, Refresh reads the count only while
the inbox is open. Remote Web serves the same view. See
[owner inbox](../docs/owner-inbox.md) and [involvement levels](../docs/involvement-levels.md).

## Trading

**Trading** (`trading.mjs`, with its wording in `trading-terms.mjs`) belongs to the instance, so it
opens on any connection, without a project. It is for research and paper simulation only: it has no
broker connection and no control that places an order. Remote Web serves the same view.

- **Overview** shows what of the setup is done or missing, the paper posture, the kill switch, open
  issues, the risk and regime guardrails with the latest paper run, promotion readiness, recent paper activity, the active risk
  limits with what is blocked or needs attention, the policy in force with its recent changes, the paper positions and exposure of each contestant, how its simulated paper orders went, its paper return and drawdown, which of its paper days are complete, waiting, missing, abandoned or damaged and which promotion gates it passes, vendor data freshness and the installed packages. It says "Ready" only when at least one
  configured market data source can be used and a Trading plan is locked. "Not enabled", "Not installed" and "No permission" are ordinary
  states, and the desktop stays connected.
- **Preview & book** pages through a dry run of a named synthetic scenario.
- **Inspection & diagnostics** loads each view on its own. Choose a paper season to see its rankings.
- **Data & proposals** shows the security master, its proposals and lookups, and the vendor archive.
  While the server has no market data configuration, or an invalid one, one explanation with the next
  step takes their place. The tab is hidden when Trading is opened from a project; use **Shared data**.
  The archive is hashed on the server, so it is read only when you ask. The desktop waits up to 120
  seconds for it and for a build; Remote Web stops waiting after about 15 seconds.

Only the instance owner decides a proposal or a review item. A proposal decision names the digest on
screen, needs a confirmation and carries its own command identifier, which is kept until the decision
is recorded. After an unknown outcome, read the proposal again before you repeat it. See
[trading data decisions](../docs/trading-data-decisions.md), and
[Trading in the clients](../docs/trading-clients.md) for how desktop, web and mobile differ.

## Checks, administration and research records

The opt-in `.venv/bin/python scripts/check_desktop_workspace.py PRIVATE_OUTPUT_DIR`
from the repository root exercises the production Electron client against a
temporary authenticated local service, captures the three README images and checks
draft/reconnect, appearance, focus and narrow-width geometry. Only the credential
picker is substituted. Synthetic human-observation records are not execution
evidence; this check makes no provider or model calls.

Connect accepts private owner-controlled header files containing
`Authorization: Bearer <control-token>` (43–4096 URL-safe token characters), with
an optional line ending. Provider keys are not control credentials. Errors give
safe next actions without displaying transport prefixes, server response bodies or
local file paths, and without replaying commands. An unreachable service and a
15-second timeout are reported separately; a failed file read or write shows only
its system error code.

Desktop gates: `npm test` and `npm run check`. On a native graphical macOS host,
`env -u ELECTRON_RUN_AS_NODE npm run test:native-screen` opens a visible window,
captures the disconnected guide and Connect dialog under
its private local evidence directory, then exits. This opt-in screen check does
not select credentials or verify the connected research journey; see the
[desktop acceptance boundary](EXECUTION.md#acceptance-evidence) for the distinction
between screenshot evidence and OS-picker acceptance.

`test/electron-bench-acceptance.cjs` is an opt-in installed-service harness. Supply
a private JSON file of endpoint/CA/project/experiment/credential **references**,
and launch Electron with `NODE_EXTRA_CA_CERTS` pointing at that public CA. It uses
the production main credential reader, creates a proposal-only draft, reviews
existing ordinary executions and quarantine metadata, saves already released
retained output bytes, exports a reproduction bundle, reconnects, and captures native
renderer pixels. It never starts a job or reports scientific success. Targeted
System Events automation attempts the actual OS picker only when available;
an unavailable Accessibility probe is recorded and the explicit main-process
file-selection fallback is **not** actual-picker acceptance. Receipts distinguish
this boundary. On uncertain mutation outcomes, inspect the existing proposal
before another run; the harness reuses an existing revision-1 draft rather than
blindly replaying create. OS-dialog pixels are not captured.
Proposal create/revise/approve keys remain stable across interrupted harness runs.
An existing matching approved proposal is inspected without repeating mutations.
Known UI fence defects are reported in the receipt; completing independent
review/export steps never relabels those defects as passed acceptance.
When references name an integration-owned managed route, its readiness/expiry is
checked before reading credentials; this harness never manages that route.
`TESSERA_BENCH_TRY_ACTUAL_PICKER=1` makes a bounded attempt at the production OS
picker. A timed-out OS interaction is not a permission-denial claim. On an OS
picker blocker, the receipt retains a private credential-header **path reference**
for a human to select through Connect; remove that 0600 header after verification.

**Administration** opens a project-scoped Setup / Targets / Secrets / Delegations /
Readiness / Audit workspace. Forms preview typed metadata before explicit confirmation;
reviews and lifecycle commands bind exact revisions. The secret form accepts no
plaintext. It supports protected same-host native macOS enrollment and explicit
synthetic fixtures. Remote enrollment, organization invitations, workload delegation
and live enablement are unavailable.
Uncertain administrative commands are never automatically retried; refresh history
before another command. See [the setup and security runbook](../docs/admin-setup.md)
for supported actions and production blockers. Remote-execution and administration
methods are wired through the self-contained sandbox preload and sender/context fences.

Task details include **Inspect / reconnect remote execution** with target,
provider/cancellation state, evidence references and live go/no-go. Human review,
queue, pause/stop and cancel are separate revision/digest-bound control commands.
The desktop never starts an agent workload; disconnect/close does not cancel one.
[Remote execution routing](../docs/remote-agent-execution.md) is offline-only and
default-disabled, not a live Salad or Kubernetes activation claim.

When the connected control service reports a held recovery state, the desktop shows
recovered history in read-only mode. It cannot clear the hold or resume mutations.
The recovery banner does not claim that the original control service or a provider
job was stopped; see [the recovery runbook](../docs/recovery.md).

The desktop app keeps credentials and HTTP requests in Electron's main process.

Task cards offer **Inspect autonomy sessions**, a bounded read-only state/plan/
checkpoint/receipt projection. It labels synthetic-only effects, pending human
review, blocked reasons, unknown billing and unassessed scientific validity.
Authoring/approval/resume are API-first; there is no terminal/browser or new effect
bridge. Stale project/connection replies are discarded. See
[bounded autonomy](../docs/bounded-autonomy.md).
The sandboxed renderer has a small operation-specific IPC bridge, a restrictive
CSP, no Node access, no remote navigation, and no external-content execution.
Each data request names its connection; switching connections cancels in-flight
reads and rejects stale replies. Mutation retries are explicit and stay with
their original command and connection.

The interface covers connections, projects, record-only plans, approval,
labbook history, attributed interaction threads/messages, pending human decisions,
campaigns and approval delegations, hosted agents, the owner inbox and involvement levels, operator health and Trading.
The decision inbox under **Plans & decisions** displays the returned scope, expiry, task basis,
and decision revision; an eligible session can explicitly approve or reject that
exact revision with an optional rationale. Resolution is an intent record only:
it does not issue a grant, start an experiment, or spend funds. Credential files are selected through a native dialog and held only in
main-process memory; saved encrypted sessions and organization login are later
work. Closing the desktop does not stop the backend.

First-run onboarding also offers a deliberately narrow **Kubernetes namespace
only** flow backed by `tessera astra-namespace`. A native picker keeps the
kubeconfig path and bytes in the main process; the renderer gets only an opaque
selection reference and basename, then supplies an explicit context and
namespace name. Inspection is read-only and labels zero-write semantics. The
contract returns target identity but intentionally does not expose arbitrary
namespace labels, so the UI does not infer ownership. Existing namespace use is
an explicit zero-write confirmation and truthfully says “connected to namespace;
control plane not installed.” A dedicated plan displays its exact digest and
expiry before a second explicit confirmation submits one `Namespace` create.
The receipt UID/resourceVersion is shown only after a returned receipt and the
success state remains “namespace created; control plane not installed.”

The namespace bridge has no renderer shell, argv, kubectl, apply, patch, delete,
Secret, or generic filesystem capability. Status/reconcile is the only follow-up
operation and is read-only and bounded. A timeout, duplicate, conflict, stale or
expired plan, or unknown create result never auto-replays create: the UI fences
the old plan and offers reconciliation. Switching project or control connection
clears the namespace UI and main-process references. The in-memory desktop
receipt is not a durable operator receipt; use the CLI's private `--receipt-output`
path for cross-restart reconciliation. Live Kubernetes use remains opt-in.

The coordinator workbench projects provider-disabled Astra conversation messages,
non-authoritative local coordinator proposals, human decision receipts, execution
milestones, and the selected experiment's evidence links and conclusion cards as
typed records. Conversation and Labbook filter that one projection rather than
copying history; Labbook includes the selected experiment's revision-bound evidence
and conclusion cards. Conversation messages, proposals, and explain-status turns
page independently, so a long category cannot hide records from another one. A
new experiment selection immediately removes the prior projection while its
complete ledger loads. Proposal cards show the complete structured candidate
(goal, criterion, protocol, variants, digests, metadata, and execution references)
before the separate human registration action. Its composer has explicit Discuss, Draft experiment, Explain
status, and Review results modes; selected task/experiment revision chips are sent
only when the human requests a turn. A turn neither approves nor executes work.
The renderer does not show or ask for raw harness/session identifiers, and stale,
offline, or held state disables its command controls.

The research-ledger panel can create a study with purpose, protocol and mode,
then register variants with method/input digests and explicit metadata. These are
attributed records; they do not launch work or prove that the supplied digests
identify a validated scientific method. Registration requires a loaded open study. A registered variant can receive a
revision-bound completed, failed, excluded, or abandoned record with explicit
manual/imported provenance. Exclusion and abandonment require a reason. Closing
a study requires every registered variant to be accounted for; it preserves all
variants and does not establish scientific validity.
Held recovery disables authoring. Context changes clear authoring drafts, and
uncertain submissions retain their command key for an explicit retry.

A loaded ledger also supports source recording, attributed support assessments,
finding proposals from explicitly selected source/variant records, and source
corrections. Acceptance shows the exact cited passages and requires an explicit
human action; unsupported or superseded citations block it. Confirmatory studies
must be closed and accounted for. Corrections preserve source versions and mark
dependent findings for review. A finding needing review can be explicitly
reaffirmed with a reason after its existing citations are supported again.
Reaffirmation preserves the statement, references, and original acceptance
attribution; superseded citations still block it. Explicit reasoned retraction
preserves a finding and its history in a terminal state, including when its
citations are no longer supported. Revision lets the reviewer narrow or supersede
a claim, explicitly selecting replacement evidence. It retains the original and
creates a linked candidate requiring separate acceptance, including in closed
studies. Superseded and retracted findings offer no further review actions.
The UI records judgment; it does not automatically
verify scientific claims or fetch cited URLs.

The panel lists a project's studies and renders
only a control-plane `complete_in_scope_study_ledger` envelope: every returned
variant, source, finding, correction, and ledger event. Recorded outcomes remain
manual or imported assertions where identified and have no execution receipt.
Source URIs are displayed as text; the renderer does not open them,
fetch external content. If the server cannot
produce its bounded complete ledger, the desktop shows an error rather than a
partial view labeled complete.

The goal-to-decision panel separately lists a project's experiments and renders
only a complete historical chain. Every immutable design revision retains its
goal, success criterion, protocol, baseline/intervention snapshots, registered
execution references, and unattempted variants. Legacy attempts and admitted
execution attempts are separate, linked projections: admitted attempts retain their
complete bounded semantic state history, latest operational sample state/cursor/time,
and exact operation/package binding, while
operation-backed legacy attempts display desired and observed states separately,
including unresolved termination. Conclusion cards retain any explicit human
supersession or retraction lineage with reason, actor, and recorded history, while
leaving the reviewed conclusion and its evidence intact. Human-reported observations
explicitly say that no operation was observed.
Explicit `legacy_operation_unverified` history remains visible as unverified;
the desktop does not invent its missing package, plan, or termination details.
Artifacts, measurements, and conclusions remain linked to their recorded
revision snapshots. The response is rejected unless its collections, identifiers,
unique records, digests, revision membership, state-history sequencing, correction
lineage, and all evidence/operation cross-links agree. After that complete read,
a human can separately approve the exact task plan, admit a variant against an
existing grant, and authorize a target-bound dispatch only for an already
packaged admitted attempt. These are distinct revision-fenced commands: approval
creates no grant, admission returns no package or dispatch, and dispatch makes no
worker or Kubernetes call. Retained artifact links, measurements, conclusion
drafting, and conclusion review stay separate human/evidence records. A requested
stop fences new work but is not a confirmed cancellation; only attributed
reconciled termination evidence is labeled confirmed, while unknown state and
exposure stay visible. Attempt `succeeded` and a reviewed conclusion remain
explicitly labeled operational/human records with scientific validity
`not_assessed`; they never display scientific success. Project or connection
switches discard pending experiment reads and commands, and incomplete,
stale-revision, or digest-inconsistent responses are not rendered. Disconnect and
reconnect re-read the durable workflow projection and never replay admission,
dispatch, stop, evidence, or conclusion commands.

“Save study ledger JSON” fetches a fresh, complete selected-study snapshot and
uses a native save dialog to create a private JSON file. Choose a new filename;
existing files are never replaced. Connection or study changes before publication
cancel the save. This also works for held restored history. The file preserves the
entire returned ledger envelope; it is not a reproduction bundle containing code,
artifacts, reports, or environment files.

The experiment view's export action (IPC `saveExperimentExport(connectionId,
experimentId)`, `experiment-export.mjs`) calls `GET /experiments/{id}/export`
through the control connection and uses a native save dialog to create a private
JSON file the same way. It is read-only and holds no authority: it never writes
the connection credential, and it refuses to overwrite an existing file. The file
is the bounded response as returned (a `409` from the server's record or size
bounds is reported, not truncated); it is a record of what is stored, not a
verdict or evidence of scientific validity, and not a reproduction bundle.

Run the dependency-free boundary tests with `npm test --prefix desktop`.
Electron 44.2.0 and its dependencies are pinned in `package-lock.json`.
Use Node 22.12 or newer, then `npm ci --prefix desktop` and
`npm start --prefix desktop` against the current control plane. The boundary tests
are dependency-free; Electron installation is required to launch the interface.

Locked dependency installation and the native Electron smoke now pass. Run:

```sh
env -u ELECTRON_RUN_AS_NODE node desktop/test/electron-smoke.cjs
```

Run this from the repository root in a desktop-capable environment. The smoke
creates a temporary npm package, then launches that package through Electron
with temporary application state and a hidden native window. It checks the real
application URL, sandboxed preload bridge, renderer errors, Node-disabled
renderer, isolation settings, and a harmless renderer-to-main `status` IPC round
trip. It confirms Electron exits before reporting success and does not connect
to a control plane. It does not establish visual, signed-package, or full
desktop E2E acceptance.

`.venv/bin/python scripts/check_desktop_control.py` additionally passes a live
synthetic decision through the actual sandboxed renderer, IPC and loopback control
API. It uses temporary control and application state, with a test-only native
file-picker stub selecting the fixture credential. The fixture verifies human
attribution and absence of execution grants or leases. It also displays all 80
synthetic registered variants and source-correction history. It selects a complete
provider-disabled goal-to-decision history, verifies historical/current design and
inconclusive-outcome labels, creates and selects a separate project through the
UI, disconnects and reconnects, and confirms the same
read-only history returns without a control-plane mutation. It also creates a new
study and registers two variants through the UI, records failed/abandoned
outcomes, closes the accounted study, and checks the stored attribution and
metadata. The fixture also verifies unsupported-citation blocking, explicit
acceptance after assessment, and correction-induced review before export. It
then verifies that
browsing left the study ledger unchanged. It saves JSON on both the active and
held restored branches and compares each file with the complete control ledger. This exposed and corrected
the desktop's identity-field mismatch with the real `/me` response. It remains a
platform fixture, not a research investigation or visual acceptance test.

Renderer tests execute the application code with synthetic DOM nodes and deferred
API replies. They verify pagination, task/thread and research-record draft/dialog
clearing on project, connection, and authentication context switches, delayed
thread selection, overlapping refreshes, and retry keys after uncertain message
or decision-resolution responses. They also verify that stale decision actions do
not cross a project switch. They do not establish visual or Electron runtime
acceptance. Unsent message drafts are cleared when switching thread, project, or
connection.

Sources: [Electron security](https://www.electronjs.org/docs/latest/tutorial/security),
[stable releases](https://releases.electronjs.org/),
[credential storage](https://www.electronjs.org/docs/latest/api/safe-storage).
## Protected secret enrollment

Administration → Secrets supports metadata proposals and independently reviewed,
one-time native macOS Keychain enrollment/import. No renderer token field or
secret-read IPC is added. Configure the trusted native Python executable and
same-host state directory explicitly; remote/Kubernetes, Windows and Linux custody
are unavailable. See [setup, topology, recovery and threat model](../docs/protected-secret-enrollment.md).
Provider live activation stays disabled. Default tests use fake custody only.
