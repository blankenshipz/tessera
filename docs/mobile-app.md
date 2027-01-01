# Tessera mobile app

`mobile/` is a native iOS and Android client for a Tessera control plane, built with Expo
(SDK 58) and React Native. It covers the desktop client's project, experiment, campaign,
approval, hosted-agent and operator-health surfaces from a phone.

The app holds no research authority. The control plane authenticates the credential, checks
every command and records every decision. A recorded approval is not evidence that anything ran.

The app deliberately has no push notifications, no offline cache of control-plane data, no deep
links, no analytics, no over-the-air updates and no web target.

**Verification status.** Type checking and the automated tests run in Node against small stubs
of React Native and the Expo modules. Some tests replay replies recorded from the real control plane.
No test exercises a device, a simulator, a network connection or an EAS build. The [device checklist](#manual-device-checklist) covers those
and must be done by a person before a release.

## Requirements

- Node 22.13 or later, or Node 24.
- For development: Expo Go on a phone, or an Android emulator or iOS simulator.
- For installable builds: an Expo account and the EAS CLI. Nothing else needs an account.
- A reachable control plane and a credential for it.

## Run in Expo Go

```sh
cd mobile
npm ci
npx expo start
```

Scan the QR code with Expo Go. No account or `.env` file is needed for this. To run under your own
Expo account, set its name for the command:

```sh
EXPO_OWNER=your-expo-username npx expo start
```

`npx expo config --type public` prints the resulting configuration; check `owner` there. The store version of Expo Go opens only the current Expo SDK, so
an older project SDK will not open there.

To reach a control plane on the development machine from an Android emulator or a USB-connected
Android phone:

```sh
adb reverse tcp:8765 tcp:8765
```

Then connect to `http://127.0.0.1:8765` with **Allow HTTP** turned on. An iOS simulator reaches
the host's loopback address directly.

Face ID and fingerprint protection of the stored credential is not available inside Expo Go.

## Build with EAS

1. Copy `mobile/.env.example` to `mobile/.env`. Git ignores `.env`.
2. Set `EXPO_OWNER` to your Expo username, and set your own bundle identifiers. Leave
   `EAS_PROJECT_ID` empty for now.
3. Run `npx eas-cli login`, then `npx eas-cli init`, and put the project ID it reports in `EAS_PROJECT_ID`. The app config
   is computed from the environment, so the CLI cannot write the ID into it for you.
4. Because `.env` is ignored by Git, it is not uploaded. Create the same variables for the
   matching EAS environment (`development`, `preview` or `production`) as well, for example with
   `npx eas-cli env:create`.
5. Build:

```sh
npx eas-cli build --profile preview --platform android
npx eas-cli build --profile preview --platform ios
```

| Variable | Meaning | When unset |
|---|---|---|
| `EXPO_OWNER` | Expo account that owns the project | omitted |
| `EAS_PROJECT_ID` | EAS project | omitted |
| `TESSERA_MOBILE_IOS_BUNDLE_ID` | iOS bundle identifier | `com.example.tessera` |
| `TESSERA_MOBILE_ANDROID_PACKAGE` | Android package name | `com.example.tessera` |
| `TESSERA_MOBILE_ALLOW_CLEARTEXT` | `1` compiles in permission for plain HTTP | HTTPS only |

None of these is a secret. Never put a Tessera credential in an Expo or EAS variable: values are
readable in the build. Signing material is managed by EAS and is not stored in this repository.

| Build profile | Purpose |
|---|---|
| `development`, `preview` | Internal distribution; Android produces an APK |
| `preview-cleartext` | `preview` with plain HTTP permitted for tailnet addresses |
| `production` | Store build, HTTPS only |

## Connect to a remote control plane

The app talks to the control plane itself, not to the [web interface](web-interface.md) server.

Remote serving needs explicit `--trusted-host` values and an HTTPS `--public-origin`. The host
name typed into the app must be one of the trusted hosts.

**Tailscale Serve (recommended).** Keep the control plane on loopback and let
`tailscale serve` provide HTTPS inside your tailnet. Replace `tessera.example.test` with your
machine's own HTTPS name:

```sh
uv run --locked tessera serve --state-dir .tessera --port 8765 \
  --trusted-host tessera.example.test --trusted-host 127.0.0.1 \
  --public-origin https://tessera.example.test
tailscale serve --bg http://127.0.0.1:8765
```

`--trusted-host` replaces the loopback defaults. The `127.0.0.1` entry keeps the desktop app and the
web interface on the same machine working.

In the app, choose **Add connection**, enter `https://tessera.example.test`, choose how to supply the
credential and connect. Later launches only need **Unlock**.

To publish the web interface from the same machine as well, give it another port, for example
`tailscale serve --bg --https=8443 http://127.0.0.1:8780`, and include that port in its
`--public-origin`.

**Reverse proxy with TLS.** Use the same two flags with the proxy's public host name. The proxy
must not redirect API requests; the app refuses redirects.

**Plain HTTP to a tailnet address.** The tailnet encrypts traffic between its own devices, but
the app cannot check that the path is on the tailnet beyond the address range. All of these are
required:

1. The build permits cleartext: Expo Go, or a build with `TESSERA_MOBILE_ALLOW_CLEARTEXT=1`.
2. **Allow HTTP** is turned on for that connection.
3. The address is loopback, an IPv4 literal in `100.64.0.0/10`, or an IPv6 literal in
   `fd7a:115c:a1e0::/48`. HTTP to any host *name* other than `localhost` is always refused, including
   tailnet names, because a name does not prove where it points.
4. That address is in the server's `--trusted-host` list.

**If connecting fails**

| Symptom | Meaning |
|---|---|
| 400 | The server probably does not list this host name in `--trusted-host`. |
| 401 | The credential is wrong, expired or revoked. |
| 404 | The address is not a control plane. It may be the [web interface](web-interface.md), which has its own port. |
| 502, 503 or 504 | A server answered, but the control plane is not running or not ready. |
| "carried a browser Origin header" | Should never appear from this app. Something between the app and the server is adding an `Origin` header. |
| "redirected this request" | Enter the final address, not one that redirects. |
| Control plane unavailable | Use **Diagnose**. It calls the public `/health/live` route without the credential, to separate an unreachable server from a refused credential. |

For problems after connecting, see [Troubleshooting](#troubleshooting).

## The credential

Each connection needs one control-plane bearer credential. There are three entry modes, and the
app never guesses between them:

- **Pick `owner.header` file.** The file is limited to 4120 bytes, and the picker's cached copy is deleted
  after reading.
- **Paste header line.** The complete `Authorization: Bearer …` line.
- **Paste token.** The token alone.

Provider keys are recognized by prefix and refused.

The `owner.header` file is the **root owner credential** of the whole instance. Anyone holding it
can approve spending. Where your deployment has enrolled people, use a person's session
credential on the phone instead: it can be revoked alone, and decisions are attributed to that
person. If you do use the owner credential, move it by a private channel, delete the copy
afterwards and turn on device authentication where it is offered.

## Feature parity with desktop

| Surface | Mobile | Notes |
|---|---|---|
| Projects | Full | List, create, select. [Choose domain modules and an involvement level](#create-a-project-and-choose-its-modules) for a new project, and add or remove modules later. A project's workspace starts with the read-only [**Project at a glance** strip](#project-at-a-glance), as on desktop. The workspace of a project that uses Materials science, Robotics or World simulation shows [module readiness and recent activity](research-modules.md#module-readiness-and-recent-activity), read-only as on desktop, with buttons that open a module's latest campaign and the project's campaigns |
| Experiments | Full | Designs, admission, dispatch, outcomes, measurements, conclusions, export |
| Runs, logs, outputs, artifacts | Full | "Logs" are stage and attempt status. Raw stdout and stderr are not retained by Tessera. |
| Plans and decisions | Full | Plan revision and approval, decisions, autonomy sessions, remote executions |
| Research ledger | Full | Studies, variants, sources, findings, program context, export |
| Conversation | Full | Threads, messages, coordinator turns, proposals, labbook |
| Operations | Full | Workers, remote workflows, grants, recovery records |
| Campaigns and approvals | Full | Approve, reject, cancel, re-approve, digests, delegations, unattended authority |
| Inbox and involvement | Full | What waits for you, decisions, and the level of a project, campaign or agent. Opens from the **Inbox** tab, which shows how many items wait, or a project's workspace. A summary counts the loaded items, and [filters](involvement-levels.md#summary-and-filters) show all open, new or snoozed ones. Shown to a person only. Experiment, module and Trading data proposal decisions need a person's session, not the root owner credential. See [the clients](involvement-levels.md#in-the-desktop-web-and-mobile-clients). |
| Hosted agents | Full | [Pause, resume and stop](#control-a-hosted-agent), questions, messages, log. Shown to a person only. Starts with the read-only [**Autonomy & guardrails** card](hosted-agents.md#the-autonomy--guardrails-card) and [**Memory & context stores** card](hosted-agents.md#the-memory--context-stores-card), as on desktop. Includes [pending MCP tool approvals](#mcp-connectors). |
| MCP connectors | Read, decide one call, revoke | Opens from **Administration**. Starts with a read-only [health overview](mcp-connectors-ui.md#the-overview-on-mobile) and [scope posture and recent activity](mcp-connectors-ui.md#scope-posture--recent-activity-on-mobile). Nothing that adds access; see [MCP connectors](#mcp-connectors) |
| Operator health | Full (read-only, as on desktop) | Opens from **More**. Shown to the root owner credential only |
| Administration | Read-only, except [MCP connector revocation](#mcp-connectors) | Opens from **More** or a project's workspace. Modules and plan definitions need no project; records and audit events do. Module and experiment-version decisions accept only the desktop or CLI label; see D2 and D3 below |
| Trading | Read-only; data decisions are in the inbox | Setup, overview, dry-run preview, inspection views, security master and archive status. Opens from **More** without a project, and from the **Trading** tile of a project that uses the module while the server has it enabled. No order or broker function exists. See [Trading in the clients](trading-clients.md). |
| Protected-secret enrollment | Desktop only | Needs the native keychain helper on the control host |
| Operator credential issuance | Desktop only | Would create a bearer token on the phone |
| Kubernetes namespace setup | Desktop only | Local to the desktop; the control plane has no route for it |

The app has no control to pause or resume a campaign; the [MCP steering tools](mcp-steering.md) do. A
`blocked` campaign, or one whose delegation lapsed, is continued by re-approving it. In the app, pause,
resume and stop exist for hosted agents only.

### Create a project and choose its modules

**New project** asks for a name, the domain modules the project uses and its involvement level. The
defaults, no module and **Hands-on**, suit a general research project. The project's workspace opens next.

To add or remove a module later, open the project, then **Domain modules**. Only a person sees the
buttons. Removing a module keeps the project's campaigns, studies and results, and is refused while an
unfinished campaign of the project uses the module. See
[modules for a project](research-modules.md#in-the-desktop-web-and-mobile-clients).

### Project at a glance

A project's workspace starts with a strip that sums up the project. It only reads: nothing can be decided,
approved or changed there.

| Tile | What it shows | Opens |
|---|---|---|
| **Involvement level** | The level in effect: Hands-on, Escalation or Autonomous. It says so when the level was lowered | – |
| **Domain modules** | The modules the project uses, and how many of them this server cannot use now | – |
| **Open escalations** | Undecided inbox items of the project, without snoozed ones, like the inbox badge | The **Inbox** tab |
| **Hosted agents** | How many agents last reported a run at work, of all agents in the project. Also how many wait on an unknown outcome or have not reported lately | The **Agents** tab |
| **External connectors** | Active connections, and those that need attention, such as a new sign-in. They belong to the server, not to this project | **MCP connectors** |

The tiles have the same words and rules as [on desktop and in the browser](web-interface.md#project-at-a-glance):

- **Who sees what.** The owner and enrolled people see every tile. An enrolled person's **External
  connectors** tile counts only their own connections. Any other credential sees only **Domain modules**,
  and the other reads are not sent for it.
- **What it never shows.** Only counts, levels, module names and times appear, never agent names, account
  labels, arguments, results or credentials.
- **"At least"** before a number means that more records exist, or may exist, than were counted.
- **When a read fails**, for example after a timeout (408), its tile keeps the last value with the time it
  was read and "may be out of date". A tile that was never read says "Not known". The rest of the workspace
  is not affected.
- **When a read is refused** (403 or 404), the whole strip is cleared until a later read succeeds. A 401 ends
  the session.
- **When the app goes to the background** during a read, the strip stays as it was. This is not a failure.
- **When it updates.** It is read when the workspace opens, when you pull the screen down and at the
  **Refresh interval**. The values of one read appear together. After you return from another screen, it says
  that it is reading again until the new values arrive.

### Approve a plan

Open a project, then **Plans**, then the plan. Its lines are the same as on the desktop and web:

| Line on the plan | Meaning |
|---|---|
| **Network: none** | No egress, public download or image build is in the plan. |
| **Network: OUTBOUND ALLOWED** | Traffic may go to the listed hosts through the allow-list proxy, up to the byte limit. |
| **Network: PUBLIC DOWNLOAD ALLOWED** | The listed files may be fetched. Each has its own **Public file** line with URL and SHA-256. |
| **Image build** | The builder, base images, registry, push setting, hosts and transfer limit. |
| **Docker** and **Sandbox** lines | The target, resource limits and pod network. |
| **Network: network terms cannot be shown** | A term is unreadable, so the screen does not claim there is no network. |

**Review approval** opens a sheet with every term and the full digest. Turn on the confirmation, then
choose **Approve this plan**. This records approval of exactly that digest and revision. It does not
run an experiment, issue a grant or spend funds.

If a plan has a term this version cannot show, a warning names the term and **Review approval** is
disabled. Update the app, or approve through the control-plane API with `POST /tasks/{id}/approve`.
See the [local API workflow](local-api-workflow.md).

**Revise proposal** replaces the approval basis, so an approved plan must be approved again. The form
names the terms it carries over unchanged. A plan whose terms or profile the form cannot express is
refused; use `PUT /tasks/{id}/plan` for those.

### Decisions on a phone

A campaign decision always reads the campaign again first. The sheet shows the full spec digest,
revision, budget cap, effect and exact spec, and requires a confirmation switch. The request
carries the expected revision and digest, so the control plane refuses it if either changed.

When a command gets no answer, the app says that the outcome is unknown. Sending the same command
again reuses its idempotency key, so it cannot be applied twice. Those keys are held in memory:
locking or closing the app discards them. Then check the record's history before repeating a
command.

### Control a hosted agent

**Agents** starts with the read-only
[**Autonomy & guardrails** card](hosted-agents.md#the-autonomy--guardrails-card): the project's involvement
level, its agents by posture, open escalations and active external MCP grants. Below it, the read-only
[**Memory & context stores** card](hosted-agents.md#the-memory--context-stores-card) counts the project's
memory records and the contexts shared with external agents. It shows only counts and times, never the contents.
Pull the screen down to read both again. The autonomy card is also read at the **Refresh interval**. The memory card
is not, because each read downloads the shared texts and files: it is read when **Agents** opens and when you pull.

Open a project, then **Agents**, then the agent. The screen shows the agent's involvement level, its
state, [why it waits and what is safe to do](hosted-agents.md#what-the-clients-show), the current run, how
the last run ended, and the time of the last report.

| Control | Effect |
|---|---|
| **Pause agent** | No new run or resume starts while the agent is paused. An open run is not stopped. |
| **Resume agent** | Clears the paused flag. It does not clear a project kill. |
| **Stop open runs** | Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns. |

Each control opens a sheet that states the effect and needs a reason of at most 200 characters. A recorded
request is not proof that the host acted; its next report shows that. After a pause or resume the app reads
the agent again and says so if the request is not in effect. If the reply to a stop is lost, request it
again: each attempt is a new request for the runs the host last reported as open. The app has no control
for the project kill.

### MCP connectors

MCP connectors are third-party tool servers for hosted agents. The
[operator guide](mcp-connectors-ui.md) explains the terms and the desktop and web screens. They need a
control plane of version 0.170.0 or later. Agents can use only servers that need no
credential, which the root owner connects on the desktop, on the web or on the
command line: see [what works today](mcp-connector-hub.md#what-works-today).

There is no sixth tab. The screens are where the related work already is:

| Where | What it shows |
|---|---|
| **More** or the project hub, then **Administration**, **MCP connectors** | The health overview with its **Needs attention** filter, then **Scope posture & recent activity**. Below them, the directory: state, last handshake and last use. Then connections with a **Service account** or **Personal: \<person\>** badge, account label, scopes and expiry. |
| A connector | Read-only detail: pinned digest, allowed hosts, tools with effect class, approval rule and idempotency mode, snapshot history, connections, active grants in this project, and recent calls |
| **Agents** | **Pending tool approvals**, above **Open questions** |
| An agent | **Connector access**: its active grants, as whom each acts, and whether each is usable now, or why not |
| The project hub | **Pending tool approvals**: how many calls are waiting. A `+` means that more exist than were read. |

The owner credential and an enrolled person can use these screens. The directory, connector detail, snapshots
and calls are read only with the owner credential. An enrolled person sees the connections, grants and
approvals that the control plane returns to them.

**Health overview.** The **MCP Connector Hub: health and status** card counts connectors and connections by state and, for
the selected project only, grants, runs waiting for an unknown outcome and calls with an unknown outcome. An enrolled person
does not see the connector and call counts. **Needs attention** limits the card and both lists to what needs a person,
including degraded or quarantined connectors, failed tests and expired grants. The card does not count tool reviews. It is read
when the screen opens, when you choose **Refresh overview** or pull the screen down, and at the **Refresh interval**. A part that
fails keeps its last values, marked as possibly out of date; a refused read clears the card; a cancelled read changes nothing.
See [The overview on Mobile](mcp-connectors-ui.md#the-overview-on-mobile) for the limits and the differences from the desktop.

**Scope posture & recent activity.** This read-only card below the overview counts, for the selected project, what active grants allow,
the tool calls that wait for approval and how the newest 200 external calls ended. It shows only counts, connector IDs and times, never
account labels, names of people, arguments or results. The call audit is not requested for an enrolled person. It is read together with the
overview. A part that fails keeps its last values, marked as possibly out of date. A refused read clears this card, and a refused read of the
overview clears both. A cancelled read changes nothing. See
[Scope posture & recent activity on Mobile](mcp-connectors-ui.md#scope-posture--recent-activity-on-mobile).

**Connector access** matches grants by the agent's principal, which agents on one host can share. A
missing record is shown as unknown, never as access. "Usable" still means within approvals and policy.

**Approve or deny a call.** Tap the request. The app reads it again and shows the connector, tool, acting
agent, whose permissions it uses, effect class, untrusted or private sources, redacted arguments,
digest and expiry. To approve, turn on the confirmation, then choose **Approve this exact call**. To refuse,
choose **Deny this call**. A reason is optional. The decision carries the digest shown, covers that call
once, and does not show that the call ran. A call that would act as a person can be decided only by that person.

**Revoke.** You can revoke a connection or a grant, with a reason and a confirmation. The owner can revoke any;
an enrolled person can revoke their own personal connection and the grants they gave. Revoking a
connection also revokes every grant that uses it. Restoring access needs the desktop or web interface.

**Left out on purpose.** The app can take connector access away but cannot add any:

- **Registration, admission, tool policy, drift review and grants.** These decide what agents may do from then on,
  and need long digests, host lists and field-level differences compared side by side. A small screen
  makes it easy to approve what was not read.
- **OAuth sign-in.** It would need a way back from the browser into the app, which means a deep link. Start
  and confirm sign-in on the desktop or web.
- **Deep links.** The app has none. Another app or a web page could use one to open a chosen approval or to
  deliver a sign-in reply that you did not start. Open requests from the list instead.

### Artifact downloads

A released artifact is read into memory, hashed on the device and compared with the digest header
sent by the control plane. Only a match is written to the cache directory and passed to the system
share sheet, and the cache file is then deleted. The share sheet does not report whether the file
was kept, so the app says "handed to the share sheet", not "saved". The limit is 64 MiB, with a
confirmation above 16 MiB.

### Empty, loading and failed screens

- **Loading.** The first time a list or record loads, a labelled loading indicator is shown.
- **Empty.** A list with nothing in it says so and, where there is one, names the next step. A
  screen that needs a project offers **Choose a project**.
- **Failed.** The reason appears in a banner. Data that was already loaded stays below it, marked
  as possibly out of date. **Try again** repeats the read; it never repeats a command. It is not
  offered when the same request would be refused again, for example when this identity has no access.
  Pull-to-refresh also works on screens that load by themselves.
- **Offline.** See [what each status means](web-interface.md#status-words). A banner on every screen shows when the data was last current. While the app is open
  and unlocked, it checks the connection by itself after 5 seconds, then 10, then 20, then every
  30 seconds. This does not depend on **Refresh interval**, and works when that is **Off**. Checks stop
  in the background and one runs at once on return. Each is a single small read; no command is ever
  sent. When the connection returns, the visible screen reloads. **Retry now** checks immediately and
  then loads the screen again, even if the check failed. It says "Still offline" if the control plane is
  still out of reach after both. Each request may wait 15 seconds for an answer, so without any answer
  this takes about 30 seconds or more. Commands stay disabled until the connection returns.

[Mobile recovery and accessibility](mobile-recovery.md) says what the app does when a screen fails.

### Accessibility

- Buttons, tabs, choices and switches have a screen-reader label, a role and their current state.
- Buttons, tabs, choices, text fields and collapsible sections are at least 44 points high.
- Titles are marked as headings, so VoiceOver and TalkBack can move between them. Table rows are
  read with their column names.
- Loading indicators are marked as busy, and banners and messages as alerts. On Android they are also
  live regions, so TalkBack can announce a change by itself. On iOS the app does not announce changes:
  move to the banner or message with VoiceOver to hear it.

These properties are covered by the automated tests, not by a check with a real screen reader. The
[device checklist](#manual-device-checklist) includes one.

## Troubleshooting

The app shows its own fixed sentences, never the server's text. For the reason behind a refusal, look
at the control plane.

| What you see | What it means | What to do |
|---|---|---|
| "Offline — showing data from …" does not clear | No usable answer has arrived since the time shown. | See [Offline does not clear](#offline-does-not-clear). |
| "Control plane unavailable." or "Control plane did not answer in time." | There was no connection, or no answer within the time limit (15 seconds for most requests). | Check the network or VPN on this device, and that the control plane is running. |
| "Control plane is unavailable or not ready (503). …" | A server answered, but the control plane is not ready. The app shows **Offline**. | Check that the control plane has finished starting and that its database schema matches its version. The app keeps checking. |
| "Control request failed (502)" or "(504)" | A proxy answered, but the control plane behind it did not. The app shows **Offline**. | Check the control plane and the proxy's upstream address. If you had sent a command, it may have been applied: check its history before sending it again. |
| "This credential expires in … minutes." or "This credential has expired." | The credential's own end time is near or past. | Get a new credential. Choose **More**, **Lock**, then **Edit or replace credential** on the connection. |
| "Reconnect with a current control-plane credential; the session may have expired or been revoked." | The control plane answered 401. The session ended, but the stored credential was kept. | **Unlock** tries the same credential again. If that fails with "Control request failed (401)", choose **Replace credential**. |
| "Control request failed (403). …" | This identity may not do that. The session continues, and nothing was approved. | Use an identity with the needed role or project access. **Try again** is not offered, because the answer would be the same. |
| "Control request failed (404). …" | The record does not exist, or this identity cannot see it. | Refresh the list and check the selected project. |
| "Control request failed (409). …" | The record changed, or its state does not allow this. The refused command was not applied. | Refresh, read the current revision and history, then decide again. |
| "Control request failed (422). …" | The control plane refused the content of the request. | Correct the form fields and submit again. |
| "Control request failed (429). …" | The control plane, or a proxy in front of it, is limiting requests. | Wait. Timed refreshes slow down by themselves. If you had sent a command, check its history before sending it again. |
| "The control plane returned an unreadable response." | Something answered, but not with Tessera data. Often it is a Wi-Fi sign-in page or a proxy's own page. | Sign in to the Wi-Fi network or leave it, then try again. Check that the address is the control plane's. |
| "The server redirected this request. …" | The address, or a Wi-Fi sign-in page, sent the app elsewhere. | Sign in to the network, or enter the final address. |
| "Command outcome is unknown. …" | The command was sent, but no usable answer came back. It may have been applied. | See [Command outcome is unknown](#command-outcome-is-unknown). |

### Offline does not clear

1. Check that this device has a network connection and, if the control plane is on a private network,
   that its VPN is connected.
2. Check that the control plane is running and ready, and that any proxy in front of it is too.
3. Choose **Retry now**. If a message appears as well as "Still offline", look it up above. "Control
   request failed (400)" usually means that the server no longer lists this host name in
   `--trusted-host`.
4. To use **Diagnose**, choose **More**, **Lock**, then try to unlock the connection. **Diagnose** appears
   when that fails. Locking clears the loaded data, and you cannot unlock again until the control plane
   answers.

### Certificates and plain HTTP

A self-signed or otherwise untrusted certificate appears as "Control plane unavailable.", and
**Diagnose** says that the server could not be reached. The app cannot tell this apart from a network
failure, and it has no setting to accept such a certificate. Open the address in the device's browser
to see the certificate warning. Then use a certificate that the device trusts, for example through
[Tailscale Serve](#connect-to-a-remote-control-plane).

Plain HTTP is refused before anything is sent, with one of these messages:

| Message | What to do |
|---|---|
| "HTTP is allowed only for loopback or a literal tailnet IP address. Use HTTPS for this host." | Use HTTPS. A host name other than `localhost` is never accepted over HTTP. |
| "This is an unencrypted HTTP address. Turn on “Allow HTTP” for this profile, or use HTTPS." | Turn on **Allow unencrypted HTTP for this address**, or use HTTPS. |
| "This build does not permit unencrypted HTTP. Use HTTPS or a cleartext-enabled build." | Use HTTPS, Expo Go, or a build made with `TESSERA_MOBILE_ALLOW_CLEARTEXT=1`. |

### Command outcome is unknown

1. Wait until the offline banner clears, or choose **Retry now**.
2. Open the record and check its history. If the command is there, it was applied; do not send it again.
3. If it is not there, send the same command again without changing it. While the app stays unlocked,
   this reuses the same idempotency key, so it cannot be applied twice. After locking or restarting the
   app that protection is gone, so rely on the history.

## Security model

- **Token storage.** The bearer token is stored only in the iOS keychain or Android's encrypted
  store through `expo-secure-store`, readable only while the device is unlocked and never moved to
  another device. Android backup is disabled.
- **Token use.** A token is sent only to the origin it was entered for. Changing a connection's
  URL requires entering a credential again. It is stored only after that origin's `/me` accepts it.
  A save removes the old token, records the address, then stores the new token, so a save that
  fails part way leaves a connection that needs its credential again.
- **Token-shaped text.** Preferences storage refuses any value with 43 or more letters, digits,
  hyphens or underscores in a row. A connection name or host name like that is refused with an
  explanation before anything is sent.
- **Memory.** While a session is unlocked the token is held in the session layer. Screens and
  controllers receive an API object without it. Locking drops it, cancels requests and clears all
  loaded data.
- **Auto-lock.** After the app has been in the background longer than the configured time
  (5 minutes by default), returning to it requires unlocking.
  This also works, with the default time, when stored preferences cannot be read at launch.
- **Session end.** A 401 ends the session and returns to the connection list, with the reason in a
  banner. The stored token is kept, so **Unlock** can retry it, or edit the connection to replace
  it. The original plan opened the Unlock screen directly; the list is used instead because every
  way of ending a session then leads to the same place. A 403 does not end the session: it means
  this identity may not use that one route.
- **What is written to disk.** Connection names, addresses, polling and appearance preferences.
  Control-plane data is never cached on disk, apart from a file being shared.
- **Errors and logs.** The app writes no logs. Error messages are fixed sentences; response text
  is never shown, and token-shaped text is redacted as a second line of defence.
- **Text.** Server and agent text is shown as plain text, never as links, Markdown or HTML.
- **Recovery hold.** When the control plane reports a restored, held state, every command is
  disabled.

**The `mobile-owner` label.** With the root owner credential, every command carries
`X-Tessera-Automation: mobile-owner`, which the control plane records with the decision. It says
the command came through this client's owner path. It is not authentication, grants nothing and
does not prove which person held the phone. Other identities never send a label.

**Residual risk.** Redirects are requested as errors and checked again after the response, but
some native network stacks may follow one before the app sees it. The device checklist
includes a test for this.

## Architecture

| Layer | Contents |
|---|---|
| `src/core` | URL, credential, redaction, errors, stores. No platform imports. |
| `src/api` | HTTP client, one function per verified route, closed request bodies |
| `src/session` | Profiles, session, settings, command ledger, selected project |
| `src/sync` | Polling, backoff, offline checks, lifecycle, list and record resources |
| `src/features/*` | `model.ts` (pure), `controller.ts` (plain TypeScript), screens |
| `src/ui`, `src/navigation` | Components, theme and router |
| `src/platform` | Adapters for storage, crypto, files, networking and app state |

Only `platform`, `ui`, screens and the navigator may import React Native or Expo modules; a test
enforces this. The rest runs in Node, so the tests build the whole app with a fake platform.

| | Decision | Reason |
|---|---|---|
| D1 | Expo SDK 58 | Expo Go opens only the current SDK |
| D2 | Automation label `mobile-owner` | `desktop-owner` from a phone would record false provenance |
| D3 | Label-gated administration is read-only | The control plane accepts only the desktop and CLI labels there |
| D4 | 401 ends the session, 403 does not | Feature detection and scoped identities legitimately meet 403 |
| D5 | Own typed stack and tab router | Route parameters are a closed set of identifiers, so no token can enter navigation state |
| D6 | Vitest in Node with stubs | Fast, low memory, no Metro or Babel |

There is no offline data cache. A stale approval screen is worse than none, and cached
research data would need its own protection at rest. While offline, the last loaded data stays
visible under a banner and commands are disabled.

Native networking adds no `Origin` header, which the control plane refuses, so the app calls the
control plane directly, without the proxy a browser client would need.

## Verification

From `mobile/`:

```sh
npm ci
NODE_OPTIONS="--max-old-space-size=1536" npx tsc --noEmit
NODE_OPTIONS="--max-old-space-size=1536" npx vitest run
gitleaks dir --redact --exit-code 1 .
```

The contract tests call this app's API and `desktop/connection.mjs` with the same arguments and
compare method, URL, body and header names. They need the repository checkout; without
`desktop/` they are reported as skipped.

`test/api/live-contract.test.ts` replays replies recorded from the real servers, and the web interface's
tests replay the same file, `web/test/fixtures/control-responses.json`. Each reply is replayed only for a
request that it was recorded for. Do not edit that file by hand.
`tests/test_web_mobile_contract_fixtures.py` fails when a server's answer no longer matches it. After an
intended change, record it again from the root of the checkout, then run both clients' tests:

```sh
TESSERA_UPDATE_CONTRACT_FIXTURES=1 uv run --locked pytest tests/test_web_mobile_contract_fixtures.py
```

Optional, with more memory:

```sh
npm run export:check
```

It exports the iOS and Android bundles to a temporary directory, checks that `metadata.json` lists
both and that neither file is missing or empty, and then removes the directory. It is the only
automated check that the real native-module imports bundle. It does not build or start the app.

The native app has no web export: `app.config.ts` lists only iOS and Android, and the packages that
`expo export --platform web` needs are deliberately not installed. In a browser, use the
[web interface](web-interface.md) instead.

`npx expo-doctor` is also useful, and needs network access.

### Manual device checklist

These cannot be automated in this repository. Do them on iOS and Android.

1. Connecting succeeds against a real control plane. This proves that no `Origin` header is sent.
2. A server that redirects is refused, and the redirect target receives no `Authorization` header.
3. HTTP to a tailnet IP works in Expo Go and in a cleartext build, and is refused in a default build.
4. The credential survives an app restart, is gone after **Sign out and forget credential**, and is
   absent from a device backup.
5. Approve and reject a test campaign. The decision event shows `automation_label: mobile-owner`
   for the owner credential.
6. Download a released artifact and compare its SHA-256 with the manifest on another machine.
   On Android, share it to an app that uploads or reads slowly and check that the received file is
   complete: the cache copy is deleted as soon as the share call returns, which may be before the
   receiving app has read it.
7. Background the app during a refresh and during a command, return to it, and check the state shown.
8. The theme follows the system setting, and each palette renders legibly.
9. With VoiceOver and with TalkBack, open a project, read a table, dismiss a message, and use
   **Try again** after turning the network off and on. Repeat with the largest system text size.

## Known limitations

- No device, simulator or EAS build has been exercised by the automated checks.
- Artifacts are hashed in memory, so older phones may fail below the 64 MiB limit.
- There is no iOS edge-swipe back gesture. Use the header button; Android's back button works.
- Idempotency keys do not survive locking or restarting the app.
- Administration decisions need a control-plane change that accepts the `mobile-owner` label. So do
  experiment, module and Trading data proposal decisions in the inbox when the app uses the root owner
  credential.
- There is no CI job for `mobile/` yet.
- MCP connector access cannot be added from the app, and connectors themselves cannot be revoked there.
- Notifications for pending approvals would need a server-side sender, which does not exist.
