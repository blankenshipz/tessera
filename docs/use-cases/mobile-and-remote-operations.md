# Mobile and remote operations

How to run Tessera on one machine and look after it from anywhere: the desktop app at your desk, the
web interface in a browser, and the mobile app on your phone.

> **Status.** Developer alpha. The mobile app is built from source and is not in an app store. Its
> automated tests run against stubs, not on a device. Trading is research and paper simulation only: no
> client can place an order.

## Who this is for

- Researchers whose campaigns run for hours and need a decision while they are away from the desk.
- Owners who approve spending and want to read exactly what they approve, also on a small screen.
- People who follow paper-trading research and want to see its records without opening a terminal.

To let an agent propose the work, read
[autonomous research agents](autonomous-research-agents.md) first. This guide is about the person who
watches and decides.

## How the clients connect

```text
 Desktop app ------- loopback or HTTPS ----------+
                                                 |
 Mobile app -------- HTTPS (tailnet or proxy) ---+--> control plane --> workers
                                                 |    127.0.0.1:8765
 Browser --HTTPS--> web server --- loopback -----+
                    127.0.0.1:8780
```

All three are clients of one control plane. It holds the records, checks the credential and decides
whether a command is allowed. Closing a client stops nothing.

| | Desktop | Remote Web | Mobile |
|---|---|---|---|
| Connects to | The control plane | The web server, which calls the control plane | The control plane |
| Needs | Node, npm and a checkout | A browser; the server needs a checkout | Expo Go, or your own build |
| Keeps the credential | For the connection | In server memory, until the session ends | In the phone's encrypted store |
| New data | **Refresh** | **Refresh** | Every 15 seconds by default; not Trading |
| Approve, reject and cancel campaigns | Yes | Yes | Yes |
| Trading | Read; the instance owner decides on data | The same | Read only |
| Label recorded with the root owner's decisions | `desktop-owner` | `desktop-owner` | `mobile-owner` |

The mobile address and the web address are different. The mobile app cannot use the web server.

## 5-minute quickstart

This runs on one computer, with no cloud account and no cost. You need Python 3.11+,
[uv](https://docs.astral.sh/uv/getting-started/installation/) and a checkout of
[the repository](https://github.com/blankenshipz/tessera).

1. Install, and create a state directory once. `init` refuses one that exists.

   ```sh
   uv sync --locked --extra mcp
   uv run --locked tessera init --state-dir .tessera
   ```

2. Start the control plane and leave it running:

   ```sh
   uv run --locked tessera serve --state-dir .tessera --port 8765
   ```

3. In a second terminal, start the web interface:

   ```sh
   uv run --locked python -m tessera_control.web_server
   ```

4. Open `http://127.0.0.1:8780`, choose the private `.tessera/owner.header` file and sign in. Create a
   project, then open **Campaigns & approvals**. It is empty.
5. In a third terminal, read the same state:

   ```sh
   curl --fail-with-body http://127.0.0.1:8765/health/live
   uv run --locked python -m tessera_control.owner_inbox_cli list \
     --owner-header .tessera/owner.header
   ```

   The first prints `{"status":"live"}`. On a new instance the second prints `0 item(s), 0 overdue`.

Narrow the browser window to 900 pixels or less to see the phone layout.

## Set up remote access

### 1. Publish both services inside your tailnet

Keep both servers on loopback and let `tailscale serve` provide HTTPS to your own devices. Replace
`tessera.example.test` with your machine's own HTTPS name. Check the arguments first; this binds nothing:

```sh
uv run --locked tessera serve --state-dir .tessera --port 8765 \
  --trusted-host tessera.example.test --trusted-host 127.0.0.1 \
  --public-origin https://tessera.example.test --check-config
```

When it prints `"status": "ok"`, run it again without `--check-config`. Then start the web server with
the address that browsers will use:

```sh
uv run --locked python -m tessera_control.web_server \
  --public-origin https://tessera.example.test:8443
```

Publish both:

```sh
tailscale serve --bg http://127.0.0.1:8765
tailscale serve --bg --https=8443 http://127.0.0.1:8780
```

- `--trusted-host` replaces the loopback defaults. Without the `127.0.0.1` entry, the web server and a
  desktop app on the same machine are refused.
- Do not use `tailscale funnel`. It publishes the service to the whole internet.
- To keep the services running, use a supervisor. See the example units for the
  [control plane](https://github.com/blankenshipz/tessera/blob/main/deploy/remote-agent-platform/tessera-control.service)
  and the [web server](https://github.com/blankenshipz/tessera/blob/main/deploy/web/README.md).

Without Tailscale, use a [reverse proxy with TLS](../mobile-app.md#connect-to-a-remote-control-plane).

### 2. Give the phone its own credential

`owner.header` is the root credential of the whole instance. A lost phone should not carry it. Enrol a
person instead: a separate human session that expires within 7 days and can be revoked alone.

Run this in a private directory on the control host. It writes two new files that only you can read:

```sh
python3 - <<'PY'
import datetime, json, os, secrets
os.umask(0o077)
token = secrets.token_urlsafe(48)
expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=6)
with open("phone.header", "x") as f:
    f.write(f"Authorization: Bearer {token}\n")
with open("phone.json", "x") as f:
    json.dump({"token": token, "label": "phone", "expires_at": expires.isoformat()}, f)
PY
curl --fail-with-body -H @FILE \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: enrol-phone-1' \
  --data-binary @phone.json http://127.0.0.1:8765/people
```

`FILE` is the path to your `owner.header`, for example `.tessera/owner.header`; keep the `@` before it. The
answer holds the `principal_id` and `credential_id`, not the token. Note both, move `phone.header` to the
phone by a private channel, then delete both files.

An enrolled person is still powerful: they can approve campaigns that spend money. They cannot decide on
security-master proposals, issue credentials, enrol people or read **Operator health**. See
[people](../people-enrollment.md).

| Later | Request, as the owner |
|---|---|
| Extend it, before it expires | `POST /people/{principal_id}/renew` with `{"expires_at": "..."}` |
| Phone lost | `POST /credentials/{credential_id}/revoke` |

Both need an `Idempotency-Key` header. After a revocation the control plane answers 401 to that credential.
To enrol again, create a new token and use a new `Idempotency-Key`. Repeat an old key only to retry the
identical request; with a different body it is refused with 409.

### 3. Connect each client

- **Browser.** Open `https://tessera.example.test:8443` and sign in. The session ends after 30 minutes
  without a request, and after 12 hours in any case.
- **Mobile.** Start the app from a checkout and scan the QR code with Expo Go:

  ```sh
  cd mobile
  npm ci
  npx expo start
  ```

  Choose **Add connection**, enter `https://tessera.example.test` and pick or paste the credential.
  For an installable app, [build it with EAS](../mobile-app.md#build-with-eas).
- **Desktop.** Run `npm ci --prefix desktop`, then `npm start --prefix desktop`. Choose **Connect** and
  give the endpoint and the credential file.

Turn on device authentication where the app offers it. Expo Go does not support it for the stored
credential. The app locks after 5 minutes in the background by default.

If a client does not connect, see [mobile](../mobile-app.md#connect-to-a-remote-control-plane) or
[web interface](../web-interface.md#troubleshooting) troubleshooting.

## A day away from the desk

You submitted a campaign with a cap of 5 dollars before leaving. A paper-trading study also runs on this
instance.

### Morning: read, then approve one campaign

1. In the app, open **Campaigns**, then the campaign that waits.
2. Choose **Review approval**. The app reads the campaign again and shows the full spec digest, the
   revision, the budget cap, the effect and the exact spec.
3. Check the images, inputs, providers and cap against what you meant to submit.
4. Turn on the confirmation and choose **Approve this exact spec**.

The request carries the digest and revision you saw. If either changed, the control plane refuses it and
nothing is approved. Approval lets the platform run the spec and spend up to its cap. It does not show
that anything ran.

The same decision from a terminal on the control host:

```sh
tessera campaign get --owner-header FILE --campaign-id CAMPAIGN
tessera campaign approve --owner-header FILE --campaign-id CAMPAIGN \
  --expected-spec-digest DIGEST
```

Copy `DIGEST` from the first command's answer after you have read the spec. The command line records its own
label, `tessera-cli:campaign-approve`, with the decision; `--automation-label` sets another. In a source
checkout, put `uv run --locked` before `tessera`.

### Midday: check progress

The campaign screen lists each stage with its status, attempts and settled cost. For a plain answer to
"what is it waiting for?", use the command line:

```sh
tessera campaign status --owner-header FILE --campaign-id CAMPAIGN
tessera campaign status --owner-header FILE --project-id PROJECT
```

It says what needs you, names the next command and changes nothing. See
[campaign status](../campaign-status.md).

### Afternoon: look at the paper-trading study

Open **More**, then **Trading**. Every client shows **Research only**, **Paper only** and
**No broker connection**. Read in this order:

1. The overview (on mobile, the first Trading screen): open issues, installed packages and the age of vendor data.
2. **Inspection and diagnostics**, **Paper seasons**, then one season: the recorded paper tournament and its rankings.
3. **Dry-run preview**: the book workflow on a synthetic scenario. It says nothing about your strategy.

Trading does not refresh by itself. Pull to refresh.

The kill switch reads **Not configured** in every client. That means its state is not known there, not
that all is well. The operator checks it on the server, where the Trading package adds this command:

```sh
tessera trading summary --state-dir STATE --operator-config OPERATOR_JSON
```

A security-master proposal is decided on the desktop or Remote Web, by the instance owner. An enrolled
person can read it, but the control plane refuses their decision with 403. Mobile shows it but cannot
decide it. See [Trading in the clients](../trading-clients.md#data-and-proposals).

### Evening: something is wrong

| You want to | Do this | What it does not do |
|---|---|---|
| Stop a campaign for good | **Review cancellation**, with a reason | Refund settled cost, or prove at once that a run ended |
| Keep an agent from starting | **Pause agent** | Stop its open run |
| Stop an agent's open runs | **Stop open runs** | Pause the agent, or cancel its campaigns |
| End a standing rule | Revoke the delegation | Cancel campaigns already approved under it |

None of the three clients can pause a campaign. The command line can. It stops new stages and leaves
running attempts alone; `tessera campaign resume` takes the same options:

```sh
tessera campaign pause --owner-header FILE --campaign-id CAMPAIGN --reason "Checking the data"
```

## Approve safely from a small screen

- **Read the digest screen, not the message that sent you there.** Names, summaries and agent text are
  claims. The digest, revision and cap come from the control plane.
- **Stop when a term cannot be shown.** The app disables plan approval if it does not know a term. Use an
  updated client.
- **Do not repeat an unknown outcome blindly.** If a command got no answer, open the record's history
  first. While the app stays unlocked, sending the same command again cannot apply it twice. Locking or
  restarting the app ends that protection.
- **Do not decide offline.** Clients keep the last data on screen, marked as out of date, and disable
  commands.
- **Leave long decisions for the desk.** Signing a [delegation](../delegated-approver.md) lets later
  campaigns spend without asking you. The app can do it; a phone is rarely the right place.

## Know when to look

The app has no push notifications. Two things help:

- The [owner inbox](../owner-inbox.md) lists everything that waits for you. Open the **Inbox** tab in the
  mobile app, or **Inbox** in the top bar of Remote Web on a small screen; both show how many items wait. See
  [the inbox in each client](../involvement-levels.md#in-the-desktop-web-and-mobile-clients). Its command
  also works on the control host, for example over SSH; `decide` needs the digest and revision that `show`
  prints.
- [Alert delivery](../operations/health-and-alerts.md#alert-delivery) sends a message to a webhook or a
  program of yours when an alert starts, worsens or clears. It covers waiting and overdue decisions,
  silent agents and delegations about to expire. You configure and schedule it yourself.

## Paper-safe defaults

You do not have to switch these on:

- A Trading request with `mode=live` is refused with `live_execution_refused`. It is not answered as paper.
- The execution simulator accepts `paper` and `shadow_live`, both simulated, and always refuses `live`.
- The dry-run preview always reports `"orders_placed": 0`.

You can check the simulator yourself, without an instance. In an environment with the
[packages installed](../trading-paper-execution.md#install-and-run):

```sh
python -m tessera_trading_execution.cli execution replay --example --verify
```

It replays synthetic data twice, checks the ledger and exits 0 when every check passes.

"Paper-safe" is about orders. A campaign on a cloud provider can still spend real money, up to the cap you
approve.

## Limits

- No device, simulator or EAS build is exercised by the automated checks. Do the
  [device checklist](../mobile-app.md#manual-device-checklist) before you rely on the app.
- Nothing can be read or decided while the control plane's host is asleep or offline.
- Remote Web records the same label as the desktop, so the record does not show which one was used.
- Remote Web stops waiting after about 15 seconds. Run long security-master builds from the desktop.
- Secret enrolment, credential issuance and Kubernetes namespace setup are desktop only.

## Next step

Try Tessera now on one concrete project: pick a job that you would otherwise walk back to your desk to check.

1. Run the [quickstart above](#5-minute-quickstart) and create that project. It needs only a checkout, and
   nothing leaves your computer.
2. Publish it to your tailnet, enrol a person for the phone, and approve one small local
   [campaign](../campaigns.md) from it. Then revoke that credential once, to know how.
3. Set up [alert delivery](../operations/health-and-alerts.md#alert-delivery) before you leave long work
   unattended.

If that one project is easier to look after, take the next step:

- **Deploy:** [installation](../installation.md) on a machine that stays on, and the
  [deploy check](../deploy-check.md).
- **Automate:** the [CLI reference](../cli-reference.md) and the
  [API and MCP quickstart](../api-mcp-quickstart.md).
- **Trading:** [quantitative trading research](quantitative-trading-research.md).

Is something missing for your workflow? [Contributing](../../CONTRIBUTING.md) explains how to propose a change.
