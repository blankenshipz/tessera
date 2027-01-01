# Web interface

The web interface opens the Tessera workspace in a browser, including on a phone. It is a small
server in front of one control plane. It has no database and grants no authority: the control plane
still decides what each credential may do.

It shows the same page as the desktop app, because it serves the desktop's own files with a mobile
layer on top.

## Start it

You need a source checkout. The `web/` and `desktop/` directories are not in the installed package.

1. Start the control plane on `127.0.0.1:8765`, as in the [quickstart](quickstart.md).
2. From the root of the checkout, in another terminal:

   ```sh
   uv run --locked python -m tessera_control.web_server
   ```

3. Open `http://127.0.0.1:8780` and sign in.

## Sign in and out

Paste the control-plane token, paste the whole `Authorization: Bearer …` line, or choose the private
`owner.header` file. Use one of these, not two. The page connects by itself afterwards; there is no
address to enter, because the server was started for one control plane.

- **A session ends** after 30 minutes without a request, after 12 hours in any case, when the server
  restarts, or when the control plane refuses the credential. The next action then returns to the
  sign-in page, which says that the session ended.
- **Signing in again in another tab** with a credential for the same identity keeps this tab working.
  Its next request picks up the new session by itself. If the other tab signed in as a different
  identity, this tab shows **Not connected** instead, and nothing it was sending is carried out as that
  identity. **Reconnect** then continues as the new identity.
- **If sign-in gets no answer** within 15 seconds, the page says that the web server or control plane did
  not answer in time and lets you try again. It cannot tell which of the two is the cause. An error from a proxy in front of it (502, 503 or 504) is also reported as
  unavailable, not as a wrong credential.
- **After too many attempts** the **Sign in** button stays disabled for as long as the server asks, at
  most two minutes. The page says when you can try again.
- **Sign out** is in the sidebar. It ends the session on the server, not just in the browser.

### Status words

The [mobile app](mobile-app.md) uses the same words where they apply. Each describes the connection to the control plane,
not whether an experiment is running.

| Status | In the browser | In the mobile app |
|---|---|---|
| **Connecting** | The page is opening its connection. | No badge. The button that was tapped shows it is busy. |
| **Online** | The control plane has answered a request successfully, and nothing since then has shown it to be offline. A refusal, such as 404 or 409, leaves the status as it was: it does not end **Offline**. | The same. |
| **Offline** | The last request got no answer, or the control plane was not ready. An error from a proxy in between (502 or 504) counts too. The screen may be out of date, commands are disabled, and the page [retries by itself](#when-the-control-plane-restarts). | The same. |
| **Not connected** | The page has no connection, for example because the control plane was down when it opened, or because it refused an action (403). It does not retry by itself. Choose **Reconnect**. | Not used. |
| Signed out | The sign-in page is shown. If the session ended by itself, the page says so. | The connection list is shown, with the reason if the session ended by itself. Choose **Unlock**, or enter the credential again. |

A refusal for lack of permission (403) ends the connection in the browser, as in the desktop app. In
**Trading** and **Inbox & involvement**, and when the page reads the module list or the plan and gate
definitions, it refuses only that request. The mobile app keeps its session and refuses only that
action. The mobile app also shows **Read-only hold** in place of Online or
Offline when the control plane was restored from a backup and is held.

### When the control plane restarts

The page notices an outage at its next request, not at the moment it starts. It then shows
**Offline** and "Control plane unreachable or not ready. Retrying automatically…".

- It checks with one small request after 5 seconds, then after 10, 20 and at most 30 seconds. It also
  checks when the device regains its network and when you return to the tab. A hidden tab does not
  check.
- When the control plane answers, the page refreshes, commands are enabled again and "Back online."
  shows for a few seconds. The sign-in session survives a control-plane restart.
- If a dialog or the administration page is open, or a form has an unfinished text or a changed
  number or choice, the page keeps it and does not reload. Commands are enabled again, and a message
  asks you to choose **Refresh** when you are done.
- A command that was interrupted may have been recorded. The page never sends it again by itself.
  After recovery it warns you, also in the dialog that is still open. Check the command's history
  before you send it again.
- **Refresh** checks at once.
- If the session ended meanwhile, or the web server itself restarted, the page returns to sign-in.

Each check counts as a request, so a visible page that is retrying does not reach the 30-minute
limit. The 12-hour limit still applies.

## Reach it from a phone

The recommended setup keeps the server on loopback and lets Tailscale provide HTTPS:

```sh
uv run --locked python -m tessera_control.web_server --public-origin https://tessera.example.test
tailscale serve --bg http://127.0.0.1:8780
```

Replace `https://tessera.example.test` with your machine's own HTTPS name, exactly as the browser shows
it. `deploy/web/README.md` in the source checkout has a systemd
unit for this setup.

If another service already uses the default HTTPS port, give this one another port, for example
`tailscale serve --bg --https=8443 http://127.0.0.1:8780`, and include that port in `--public-origin`.

To add it to a home screen, use **Share > Add to Home Screen** on iOS or **Install app** on Android.
It does not work offline: research data is never cached on the device.

For a native app instead, see the [mobile app](mobile-app.md). It connects to the control plane
directly and does not use this server.

### On a small screen

The page switches to a phone layout at 900 pixels wide or less, and on a phone held sideways:

- **Menu** opens the sidebar with projects, views, administration and sign-out. Choosing a project or
  view closes it, and so do **Close menu**, a tap outside it, and Escape.
- The top bar shows the project, the view and the connection state.
- Messages stay visible below the top bar while you scroll.
- Dialogs fill the screen, with their buttons at the bottom.
- On narrow phones, table rows become labelled cards.

### When the connection drops

While the page first connects it shows "Connecting to the control plane…". If the control plane cannot
be reached, the page says so and keeps checking by itself, at most 30 seconds apart. A hidden
tab does not check; it checks again when you return to it. **Retry now** checks at once, or as soon as
a request the page is already making ends. When the connection returns, the page reloads its records,
unless that would discard open work; then it tells you to refresh when you are done.

### Keyboard and screen readers

- Press Tab once on a fresh page for **Skip to workspace**, which jumps past the sidebar.
- The control that has keyboard focus is always outlined.
- On a small screen the open menu is announced as a dialog. Tab stays inside it, and closing it returns
  focus to **Menu**.
- Connection changes are announced. Repeated automatic checks are not.
- Sign-in errors are announced, and focus returns to the field to correct.
- Spinning and sliding effects stop when the device asks for reduced motion.

### Options

| Flag (environment) | Default | Meaning |
|---|---|---|
| `--host` (`TESSERA_WEB_HOST`) | `127.0.0.1` | Address to listen on |
| `--port` (`TESSERA_WEB_PORT`) | `8780` | Port to listen on |
| `--upstream` (`TESSERA_WEB_UPSTREAM`) | `http://127.0.0.1:8765` | The control plane: HTTPS, or HTTP on loopback |
| `--public-origin` | none | External origin behind `tailscale serve` or a reverse proxy |
| `--allowed-host` | loopback names | Another host name browsers may use; repeatable |
| `--tls-cert`, `--tls-key` | none | Serve HTTPS directly |
| `--tailscale-http` | off | Allow plain HTTP on a tailnet address |
| `--session-ttl` | `12h` | Longest session |
| `--session-idle` | `30m` | Sign out after this long without a request |
| `--max-sessions` | `8` | Sessions at once; the oldest is dropped |
| `--desktop-dir`, `--web-dir` | the checkout | Where the page files are read from |

The server exits with status 2, before opening a socket, when the address is unsafe:

- Any address other than loopback needs TLS, or `--tailscale-http` with an address in
  `100.64.0.0/10` or `fd7a:115c:a1e0::/48`.
- `0.0.0.0` and `::` always need TLS.
- Any address other than loopback also needs `--allowed-host` or `--public-origin`.

## Approve a plan

Open **Plans & decisions**. Each plan lists the terms its digest covers. The desktop, web and mobile
apps show the same lines:

| Line on the plan | Meaning |
|---|---|
| **Network: none** | No egress, public download or image build is in the plan. |
| **Network: OUTBOUND ALLOWED** | Traffic may go to the listed hosts through the allow-list proxy, up to the byte limit. |
| **Network: PUBLIC DOWNLOAD ALLOWED** | The listed files may be fetched. Each has its own **Public file** line with URL and SHA-256. |
| **Image build** | The builder, base images, registry, push setting, hosts and transfer limit. |
| **Docker** and **Sandbox** lines | The target, resource limits and pod network. |
| **Network: network terms cannot be shown** | A term is unreadable, so the screen does not claim there is no network. |

**Approve this plan** records approval of exactly that digest and revision. It does not run an
experiment, issue a grant or spend funds.

If a plan has a term this version cannot show, a warning names the term and approval is disabled.
Update the checkout and restart the server, or approve through the control-plane API with
`POST /tasks/{id}/approve`. See the [local API workflow](local-api-workflow.md).

**Revise this proposal** replaces the approval basis, so an approved plan must be approved again.
The form names the terms it carries over unchanged. It refuses a change it cannot express, such as a
different profile on a plan with network terms; use `PUT /tasks/{id}/plan` for those.

## Control a hosted agent

Open a project, then **Hosted agents**, then the agent. The page shows the reported state, the paused flag,
the project kill, the current run, the last run's outcome and harness code, and the time of the last report.
The view does not poll; use **Refresh** for a new reading.

| Control | Offered when | Effect |
|---|---|---|
| **Pause agent** | Not paused | No new run or resume starts. An open run is not stopped. |
| **Resume agent** | Paused | Clears the paused flag. It does not clear a project kill. |
| **Stop open runs** | Always | Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns. |

Each control opens a dialog that states the effect and needs a reason of at most 200 characters. Only a
person can use them. A recorded request is not proof that the host acted; its next report shows that.

## Inbox and involvement

**Inbox & involvement** lists what waits for your decision and sets how much a project may decide without
you. It opens without a project. Its badge counts the items that wait; on a phone the count is also on
**Inbox** in the top bar, which opens the view. See
[how to decide an item and change a level](involvement-levels.md#in-the-desktop-web-and-mobile-clients).

## Create a project and choose its modules

**New project** asks for a name, the domain modules the project uses and its involvement level. The
defaults, no module and **Hands-on**, suit a general research project. To add or remove a module later,
choose **Domain modules** under the project title. Removing one keeps the project's campaigns, studies
and results, and is refused while an unfinished campaign of the project uses the module. See
[modules for a project](research-modules.md#in-the-desktop-web-and-mobile-clients).

## Project at a glance

A project opens in **Experiments**. The strip at the top of that view, in the desktop app and in the
browser, sums up the project. It only reads: nothing can be decided, approved or changed there. The mobile app
has [the same strip](mobile-app.md#project-at-a-glance) at the top of a project's workspace.

| Tile | What it shows | Opens |
|---|---|---|
| **Involvement level** | The level in effect: Hands-on, Escalation or Autonomous. It says so when the level was lowered | – |
| **Domain modules** | The modules the project uses, and how many of them this server cannot use now | – |
| **Open escalations** | Undecided inbox items of the project, without snoozed ones, like the inbox badge | **Inbox & involvement** |
| **Hosted agents** | How many agents last reported a run at work, of all agents in the project. Also how many wait on an unknown outcome or have not reported lately | **Hosted agents** |
| **External connectors** | Active connections, and those that need attention, such as a new sign-in. They belong to the server, not to this project | **MCP Connectors** |

- **Who sees what.** The owner and enrolled people see every tile. An enrolled person's **External
  connectors** tile counts only their own connections. Any other credential sees only **Domain modules**,
  and the other reads are not sent for it.
- **What it never shows.** Only counts, levels, module names and times appear, never agent names, account
  labels, arguments, results or credentials. A module that this version does not know is only counted.
- **"At least"** before a number means that more records exist, or may exist, than were counted.
- **When a read fails**, for example after a timeout, its tile keeps the last value with the time it was
  read and "may be out of date". A tile that was never read says "Not known".
- **When a read is refused** (401, 403 or 404), the whole strip is cleared until the next **Refresh**.
- **When it updates.** It is read when the project opens and on **Refresh**, and the values of one read
  appear together. The level, inbox, agents and modules also update when you open or change them elsewhere
  in the workspace. The connectors update only when the project opens or on **Refresh**.

## Trading

**Trading** in the **Server** group opens without a project. A project that uses the Trading module also
lists **Trading** in its **Workspace** group; the setup and **Shared data** stay under **Server**.
Trading is for research and paper simulation only and has no order control.
[Trading in the clients](trading-clients.md) describes its views, states and decisions.

## What differs from the desktop app

| Feature | In the browser |
|---|---|
| Study and experiment export | A normal browser download. "Saved" means it was handed to the browser, which does not report a cancelled download. |
| Released artifact download | The SHA-256 is checked first. This needs HTTPS (or `localhost`); over plain HTTP the download is refused. |
| Trading vendor archive status and builds | The web server stops waiting after about 15 seconds; the desktop waits up to 120. A longer build continues on the server. |
| Secret enrollment | Desktop only. It needs the native keychain helper on the control host. |
| Credential issuance | Desktop only. It would put a new bearer token in the browser. |
| Kubernetes namespace setup | Desktop only. It needs the native kubeconfig picker. |

Decisions made here are recorded with the automation label `desktop-owner`, the same as the desktop
app, because several control-plane commands accept only that label. The record therefore does not
show which of the two was used. Reads do not send the label and do not need it: who is signed in decides
what is shown. The instance owner sees the
[owner-only Trading fields](trading-api-and-mcp.md#owner-only-fields) here as on the desktop, and everyone
else gets the reduced view. The same holds for the Trading module's config on the **Modules** page and in the
inbox, which [say that it is visible to the owner only](trading-clients.md#the-modules-config).

## Troubleshooting

| What you see | What to do |
|---|---|
| "Sign-in failed" | Check that the credential belongs to this control plane and has not expired or been revoked. A provider key is not accepted. |
| "Signing in…" does not finish | It ends after 15 seconds with a message. |
| "The Tessera web server or control plane did not answer in time", or "… is unavailable" without a number, at sign-in | Either one may be the cause. Check that the web server is running and that this device can reach it. Then check that the control plane is running and answers at the `--upstream` address: it may accept connections without answering. |
| "The Tessera web server or control plane is unavailable (502)", or 503 or 504, at sign-in | A proxy answered instead of the web server. Check that the web server is running and that the proxy points to its port. This does not mean that the credential is wrong. |
| "Your session ended" | Sign in again. See [when a session ends](#sign-in-and-out). |
| **Not connected** after "Control request failed (403)" | The identity may not do that, or another tab signed in as a different identity. Choose **Reconnect** to continue. Repeating an action that is not permitted disconnects the page again. |
| "Too many sign-in attempts" | Wait until the **Sign in** button is enabled again. Behind a proxy, all devices share the limit. |
| "Control plane is unavailable", "Control plane unavailable", or **Offline** that does not clear | Check that the control plane is running at the `--upstream` address. |
| "Control plane is unavailable or not ready (503)" | The control plane answered, but is not ready. Check that it has finished starting and that its database schema matches its version. A command also gets this message when it was refused because of a sign-in in another tab and the connection failed before it could be repeated. In both cases the command was not carried out. |
| "Command outcome is unknown" | The command may have been recorded. When the page is **Online** again, check the command's history before sending it again. |
| **Offline** behind a reverse proxy that returns 504 | The proxy gave up waiting. Check that the web server and control plane are running, and that the proxy waits longer than 15 seconds. The page retries by itself. |
| "Control request failed (502)" while **Online** | The reply was larger than the [limit](#limits). The control plane itself is reachable. |
| "refused this web server's address" | The control plane was started with `--trusted-host`, which replaces its loopback defaults. Add `--trusted-host 127.0.0.1` to it. |
| "Host is not allowed" | Open the exact `--public-origin` address, or add the name with `--allowed-host`. |
| "Origin is not allowed" | `--public-origin` differs from the address in the browser. Compare the scheme, name and port. |
| "Artifact download needs HTTPS" | Open the page over HTTPS or on `localhost`. |
| The server exits with status 2 | The reason is printed. See the rules under [Options](#options). |
| The page still looks old after an update | Restart the server. It reads its files once, at startup. |

## Security

**Credential.** The browser sends the token once, at sign-in. The server checks it with `GET /me`
and keeps it in memory. It is never written to disk or a log, and never sent back. The browser holds
only an `HttpOnly`, `SameSite=Strict` session cookie. Restarting the server ends every session.

Whoever holds an unlocked, signed-in phone can do everything that credential allows. Signing in with
a narrower credential than the root owner's limits that.

**Requests.** Every API request needs a per-session CSRF token. Changes must also come from the
configured origin. The `Host` header must be on the allowlist.

**Reachable routes.** Only the routes in `web/proxy-allowlist.json` are forwarded. They match the
desktop app's own requests, without credential issuance and secret enrollment. The server builds the
upstream request itself, so a browser cannot choose the control plane, credential or headers.

The one exception is `GET /mcp-oauth/callback`, which the server answers itself. It is
unauthenticated, because a sign-in provider's redirect carries no session cookie. It forwards only the
`state` and `code` values and the cookie that the sign-in gave this browser to the control plane, always returns the same static page, and allows 20
requests a minute per network address. Page scripts cannot reach it through the API proxy. See
[MCP Connectors: security notes](mcp-connectors-ui.md#security-notes).

**HTTPS.** Whether the cookie is `Secure` depends on the startup flags. `X-Forwarded-*` headers are
ignored.

**Sign-in attempts.** Five failures per minute are allowed per network address. Behind
`tailscale serve` or another proxy, every device shares one address, so one device's failures can
make the others wait a minute.

### Why it is built this way

- The control plane refuses any request with an `Origin` header, so a browser cannot call it. A
  server-side proxy is required.
- `desktop/index.html` blocks all network access in its own policy. The server removes that element
  and sends a stricter policy as a response header. If the desktop page changes in a way the server
  does not recognise, it refuses to start.
- The browser runs the desktop's `connection.mjs` unchanged, so request validation stays in one
  place.
- There is no pairing code. Pairing would make this server a permanent credential holder.

## Limits

- Requests are limited to 128 KiB, and replies to 4 MiB (64 MiB for a released artifact).
- A request that takes longer than 15 seconds is abandoned, as in the desktop app. A large artifact
  can hit this on a slow connection.
- Wave labels and agent run IDs that contain `..` cannot be opened here.

## Mobile device checklist

The automated tests check the layout rules but do not run a phone browser. Before relying on a
release, go through this list on a current iPhone (Safari) and Android phone (Chrome), over HTTPS.

- [ ] Sign in by pasting a token, then again by choosing `owner.header`.
- [ ] A wrong token shows an error and clears the field.
- [ ] No view scrolls sideways, in portrait or landscape.
- [ ] A plan with network access shows **OUTBOUND ALLOWED**, and its digest wraps inside the revise dialog.
- [ ] A message caused by a button far down the page is visible without scrolling.
- [ ] The menu opens; the page behind it does not scroll or respond.
- [ ] The menu closes on a tap outside it, on choosing a project or view, and with Escape on a
      hardware keyboard.
- [ ] The top bar shows the current project, view and connection state, clear of the notch.
- [ ] Tapping a text field does not zoom the page.
- [ ] A long dialog scrolls, and its buttons stay reachable above the keyboard and home indicator.
- [ ] Operator health tables read as labelled cards in portrait.
- [ ] A study export and a released artifact download arrive with the right name and content.
- [ ] In airplane mode the next action shows **Offline**; after reconnecting, the page recovers by itself.
- [ ] After the idle limit, the next action returns to sign-in with an explanation.
- [ ] Added to the home screen, it opens without browser controls and with the Tessera icon.
- [ ] **Sign out** returns to sign-in, and the back button does not show the workspace.
- [ ] VoiceOver or TalkBack announces the menu as expanded or collapsed, and stays inside it while it is open.
- [ ] While offline, **Retry now** is easy to tap, and its result is announced.
