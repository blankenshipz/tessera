# MCP Connectors: operator guide

An MCP connector is a third-party tool server that hosted agents can be allowed to call. This guide
covers the screens for registering connectors, connecting accounts, granting access, approving calls
and auditing them, on the desktop, in the browser and on a phone.

Registering or connecting a connector gives no agent access. Only a grant does, and the control plane
checks every call against it. The screens hold no authority of their own.

**Status.** You can register, test, admit, review and revoke connectors. No agent can use one yet: a
sign-in cannot start (`oauth_unavailable`), nothing else creates a connection, and without a connection
there is nothing to grant. The steps below that need a connection describe screens that wait for that
work. See [what works today](mcp-connector-hub.md#what-works-today). The screens need a control plane
of version 0.170.0 or later; with an older one, they report that the read failed. The automated tests use
synthetic replies, not a real connector or provider.

## Where to find it

| Task | Desktop and web | Mobile app |
|---|---|---|
| Connectors, connections, grants, audit | **MCP Connectors** in the **Server** group, or the same tab inside **Administration** | **More** or the project hub, then **Administration**, then **MCP connectors** |
| Decide a waiting tool call | **Hosted agents**, then **Pending MCP tool approvals** | **Agents**, then **Pending tool approvals** |

Pending tool approvals are separate from **Open questions**: an answer to a
question is information for the agent, while an approval permits one call.

You need the owner credential or an enrolled person's session, and a selected project. Any other identity
sees an explanation, and nothing is requested. The desktop and web pages do not
refresh by themselves; choose **Refresh** to see changes.

## From registration to first use

1. **Register** the connector. It starts as a draft that agents cannot use.
2. **Test** it. This reads the server's identity and tool list and calls no tool.
3. Check the endpoint, allowed hosts, tools and pinned digest, then **admit** it.
4. **Connect** an account, and confirm that it is the one you meant.
5. Review each tool's effect class and approval rule. Make them stricter where in doubt.
6. **Grant** one agent the fewest tools it needs, in one project, with a short expiry.
7. Watch **Pending MCP tool approvals** and the call audit.

## Directory

Each card shows:

| Field | Meaning |
|---|---|
| State | Where the connector is in its lifecycle, such as `draft`, `admitted`, `active`, `degraded` or `revoked`, with a reason if one is recorded |
| Source | A reviewed catalog entry, or a custom server registered by the owner |
| Last handshake | Whether the last contact succeeded, when, and any error; "never tested" if there was none |
| Pinned digest | The digest that identifies exactly what is admitted |
| Last use | When it was last used |

A successful handshake shows that the server answered then. It does not show that the server is safe or
that its tools work.

- **Register a connector.** Choose a catalog entry by key, or describe a custom server: a short name, a
  display name, an endpoint such as `https://mcp.example.com/mcp`, a sign-in method and the allowed hosts.
  The endpoint must use HTTPS on port 443, without credentials, query or fragment. The allowed
  hosts must be DNS names and include the endpoint's own host. Custom servers may use no sign-in or a
  service token. Account sign-in (OAuth) and personal connections need a catalog entry.
- **Test connection.** Contacts the server and lists its tools, or shows why that failed.
- **Admit connector.** Offered for a draft with a digest. The dialog shows the exact digest and asks you to
  accept that every read sends its results to the model provider the agent uses. The request carries the
  digest and revision you saw, so a connector that has changed since can be refused.
- **Revoke connector.** Permanent. It destroys the stored secrets and revokes every connection and
  grant that uses the connector. A reason is required.

No form here has a field for a token. A service token is entered on the control host through
protected enrollment.

## Connector detail

**Open connector** shows the endpoint, sign-in method, authorization endpoint, pinned digest and:

- **Allowed hosts:** the egress allowlist, as host and port. Look for hosts you do not expect.
- **Tools:** the server's own description, plus the policy that applies:

  | Field | Meaning |
  |---|---|
  | Effect class | What a call may do, from least to most: `read_only`, `write_idempotent` (safe to repeat), `write_external` (visible to other people), `destructive_or_financial` (irreversible, administrative or paid) |
  | Approval rule | When a person must approve: `always`, `default` (follows the project's involvement level) or `relaxed` |
  | After an unknown outcome | The idempotency mode: how a call is treated when nobody knows whether it ran |

  A tool can also be marked `quarantined` or `disabled`.
- **Snapshots:** every recorded version of the server's tool list, newest first, with its status, digest,
  time and reviewer.

### Policy overrides

Change a tool's effect class or approval rule, then choose **Save policy**.

- **Stricter** changes, such as raising the effect class, are sent directly.
- **Looser** changes, such as lowering the effect class or relaxing the approval rule, open a dialog
  that shows both values and requires a confirmation. A change that is stricter in one field and looser
  in the other counts as looser, and so does one the page cannot compare.

Lower a class only if the account behind the connector really cannot do more than the lower class
describes. The server's description of a tool is not evidence of that.

### Drift review

When a server changes its declared tools, the new snapshot waits as `pending_review`. The page compares
it with the last approved snapshot, field by field: subject, field, before and after. Added, removed and
duplicate tools have their own rows. Without an approved snapshot, everything is shown as new.

- **Approve snapshot** lets agents see exactly these descriptions and schemas. It does not vouch for how
  the server behaves.
- **Keep quarantined** leaves the changed tools unavailable to agents.

Both need a reason and carry the digest of the snapshot you reviewed. Read changed descriptions as
closely as changed schemas: an agent's model reads them, so they can carry instructions. If the full
snapshot was not returned, no decision is offered and it stays quarantined.

## Connections

A connection is one account at the outside service. Its badge says whose permissions are used:

| Badge | Meaning |
|---|---|
| **Service account** | A shared account made for this purpose |
| **Personal: \<person\>** | That person's own account. The outside service sees the person, not a bot. |
| **Unknown principal** | The kind was not recorded. Find out before relying on it. |

Each card also shows the external account label, connector, state, granted scopes and secret expiry.
Prefer a service account with narrow scopes.

### Connect an account

1. Open an admitted catalog connector that uses OAuth and choose **Connect a service account** or
   **Connect as yourself**.
2. The provider's sign-in page opens: in your default browser from the desktop app, or in the same tab from
   the web interface. The sign-in uses OAuth with PKCE. The address is opened only if it matches the authorization
   endpoint pinned in the connector record; otherwise it is refused and nothing opens.
3. Sign in there. The page you land on never says whether sign-in succeeded.
4. Return to Tessera, open **MCP Connectors** and choose **Refresh connections**.
5. The card says **Connected as \<account\>**. Choose **Confirm this account** only if that is the account
   you signed in with. Nothing is connected until you do.

Only the person who started a sign-in is offered its confirmation. If you do not recognize the account, do not confirm. Your
browser may have been signed in to a different one: sign out at the provider and start again.

- **Sign in again** renews an existing connection, with the same confirmation step. For a personal
  connection, only its owner is offered this.
- **Revoke connection** destroys the stored secret and revokes every grant that uses it. If the page says
  that the service did not confirm revocation, remove the access at the service too.

## Grants

**Show grants** on a connection opens a table of its active grants, with agents as rows and projects as
columns. At most 25 projects are read, starting with the selected one. The page says when some are not
shown or could not be read; "unavailable" does not mean "none".

To create a grant:

1. Enter the agent's principal ID and choose the project.
2. Choose **Exact tools** or one **Tool class**. Exact names are safer; a class covers every tool in it.
3. Set the ceiling (**Most it may do**), calls a day and expiry.
4. Choose **Review grant**. A plain-language summary says which agent may use which tools in which project,
   the most it can do, until when, and as whom it acts. For a personal connection, it warns that what the agent
   reads can appear in run logs and reports that others in the project can see.
5. Read it, then choose **Create this grant**. Editing the form discards the review.

| Limit | Value |
|---|---|
| Expiry | 1 to 365 days; at most 30 for a personal connection |
| Unattended use | Read-only grants only |
| Personal connection | Never `destructive_or_financial`; only its owner can grant it |

A grant cannot be edited. To change it, revoke it and create another. **Revoke grant** needs a reason and
does not undo calls that already ran. Tool approvals and stricter project, agent or connector limits still
apply to a granted tool.

## Pending tool approvals

Each request covers one exact call, once. Before deciding, read:

| Field | What to check |
|---|---|
| Connector and tool | Is this the service and action you expect? |
| Agent | Which agent is acting |
| Acts as | The service account or person whose permissions the call would use |
| Effect class | How much harm a wrong call could do |
| Arguments (redacted) | Recipients, amounts, names. Redacted values are hidden from you. |
| Untrusted or private sources in this run | The taint sources: content the run has read that could have steered it, or that could leak. "not recorded" is not the same as "none". |
| Call digest | Identifies the exact unredacted arguments; your decision is bound to it |
| Expires | An expired request is denied |

Choose **Approve this exact call** or **Deny**. Approval permits the call; it does not show that it
ran. Check the call audit for the outcome.

A call that would act as a person can be decided only by that person. Approval is also blocked when the request
has expired, or when its digest or arguments are missing. If a request surprises you, deny it and
look at what the run was doing.

## Call audit

**Call audit for this project** lists calls and refusals for the selected project. Filter by agent ID, person ID,
connector ID or outcome, then choose **Show calls**. **More calls** loads the next page.

**Permissions used** shows the service account or person whose access the call used. **On behalf of** shows
the person it was made for, or "nobody".

| Outcome | Meaning |
|---|---|
| Started, no result recorded (`intent`) | The call was about to be made. It may have run. |
| Succeeded (`succeeded`) | The service reported success |
| Failed (`failed_definite`) | It definitely failed |
| Unknown (`outcome_unknown`) | It may have taken effect. Check at the service before repeating it. |
| Refused (`refused`) | Tessera did not allow it; a refusal code says why |

## If something looks wrong

Use the narrowest action that stops the problem:

1. One call: **Deny** it.
2. One agent in one project: **Revoke grant**.
3. One account, for example after a leaked credential: **Revoke connection**, and remove the access at the
   service too.
4. The whole service: **Revoke connector**. This is permanent.

Then filter the audit by connector and look for `outcome_unknown` and `intent` rows.

## Security notes

**Outside text.** Server names, tool descriptions, account labels, arguments and errors come from third
parties. They are shown strictly as plain text, never as markup or links. Control,
direction-changing and zero-width characters are made visible, so that text cannot hide what it says.

**Identity checks.** Each client checks the identity before sending an MCP connector request, and refuses
unless it is the owner credential or an enrolled person. This prevents an agent or operator session from
issuing requests meant for people. It also matters because a 403 ends a desktop or web session. The
check is a safeguard in the client; the control plane must still authorize every request.
The mobile app is stricter: it reads the directory, connector detail and call audit only with the owner credential.

**Sign-in addresses.** The scheme, host and port must match the pinned authorization endpoint. The web
interface accepts HTTPS only. The desktop also accepts plain HTTP when the pinned endpoint is on loopback.

**Web sign-in callback.** The provider returns the browser to `/mcp-oauth/callback` on the
[web interface](web-interface.md) server. This route:

- is unauthenticated, because the provider's redirect does not carry the strict session cookie. It is bound
  to the sign-in by the one-time `state` value, which the control plane must check;
- forwards only `state` and `code`. Missing, repeated, malformed or oversized values are refused;
- always returns the same static page. The page repeats nothing from the request and does not say whether the
  sign-in succeeded. The HTTP status shows only a malformed request (400) or too many requests (429);
- is limited to 20 requests a minute per network address. Devices behind one proxy share that limit;
- is excluded from the web proxy allowlist, so page scripts cannot reach it through the API proxy.

Completing the callback connects nothing. The signed-in person must still confirm the account.

## What the mobile app can do

The first mobile version can read, decide one exact call, and take access away. It cannot add access.

| Action | Desktop and web | Mobile |
|---|---|---|
| Read directory, connector detail, snapshots and calls | Yes | Yes, with the owner credential |
| Approve or deny one exact pending call | Yes | Yes |
| Revoke a connection or grant | Yes | Yes |
| Register, test, admit or revoke a connector | Yes | No |
| Start or confirm an OAuth sign-in | Yes | No |
| Create a grant or change tool policy | Yes | No |
| Review drift | Yes | No |

What the phone cannot do is left to the desktop, the web interface or an owner command line, where the
control plane's version provides one. See [MCP connectors in the mobile app](mobile-app.md#mcp-connectors)
for its screens and the reasons.

## Troubleshooting

| What you see | What to do |
|---|---|
| "MCP connectors are visible to the owner or an enrolled person only" | Connect with the owner credential or a person's session. |
| "Could not read pending tool approvals", or a 404 on this page | The control plane may not provide these routes. See the status at the top. |
| **Not connected** after "Control request failed (403)" | The control plane does not allow this identity to do that. Reconnect; repeating the action disconnects again. |
| "This connector has no pinned authorization endpoint" | Sign-in cannot start safely. Check the connector record; do not open a sign-in address by hand. |
| "the authorization URL does not match this connector's pinned authorization endpoint" | Nothing was opened. Treat it as a possible misconfiguration or attack and check the connector before retrying. |
| No account to confirm after signing in | Refresh connections. If it is still missing, the sign-in was cancelled, expired or refused. Start again. |
| The callback page returns 429 | Wait a minute, then start the sign-in again. |
| "This request is no longer current", or "Review the grant again" | The page or project changed after you opened the review. Open it again and re-read it. |
