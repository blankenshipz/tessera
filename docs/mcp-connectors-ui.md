# MCP Connectors: operator guide

An MCP connector is a third-party tool server that hosted agents can be allowed to call. This guide
covers the screens for registering connectors, connecting accounts, granting access, approving calls
and auditing them, on the desktop, in the browser and on a phone.

Registering or connecting a connector gives no agent access. Only a grant does, and the control plane
checks every call against it. The screens hold no authority of their own.

**Status.** The owner can register, test, admit, review and revoke connectors. On desktop and web, the
root owner can also [connect a server that needs no credential](#register-a-connection-without-a-sign-in),
and then grant it. **A sign-in cannot start yet** (`oauth_unavailable`), and a connection with a fixed
token is a record only. See [what works today](mcp-connector-hub.md#what-works-today). The screens need a control plane
of version 0.170.0 or later; with an older one, they report that the read failed. The automated tests use
synthetic replies, not a real connector or provider.

For the same steps on the command line, from registration to cleanup, follow
[connecting an external MCP tool safely](connect-external-mcp-tool.md).

## Where to find it

| Task | Desktop and web | Mobile app |
|---|---|---|
| Connectors, connections, grants, audit | **MCP Connectors** in the **Server** group, or the same tab inside **Administration** | **More** or the project hub, then **Administration**, then **MCP connectors** |
| Decide a waiting tool call | **Hosted agents**, then **Pending MCP tool approvals** | **Agents**, then **Pending tool approvals** |

Pending tool approvals are separate from **Open questions**: an answer to a
question is information for the agent, while an approval permits one call.

You need the owner credential or an enrolled person's session, and a selected project. Any other identity
sees an explanation, and nothing is requested. Only the owner can register, admit or revoke a connector,
review its snapshots, change its tool policy, or register and confirm a connection without a
sign-in; an enrolled person who tries is refused with `owner_only`.
Enrolled people manage and revoke only their own personal connections. The desktop and web pages do not
refresh by themselves; choose **Refresh** to see changes.

## From registration to first use

1. **Register** the connector. It starts as a draft that agents cannot use.
2. **Test** it. This reads the server's identity and tool list and calls no tool.
3. Check the endpoint, allowed hosts, tools and pinned digest, then **admit** it.
4. **Connect** an account, and confirm that it is the one you meant.
5. Review each tool's effect class and approval rule. Make them stricter where in doubt.
6. **Grant** one agent the fewest tools it needs, in one project, with a short expiry.
7. Watch **Pending MCP tool approvals** and the call audit.

## Overview

On desktop and web, the page starts with **MCP Connector Hub: health and status**. It sends only GET requests, and it uses
the same routes as the rest of the page and **Hosted agents**. It counts what you may see: an enrolled person sees
only their own personal connections and the grants on them. The call audit covers everyone in the project, so the overview does
not request it for an enrolled person. It shows a note in place of the calls with an unknown outcome. Mobile has a smaller overview with the same name; see
[The overview on Mobile](#the-overview-on-mobile) for what differs. Everything before that part is about desktop and web.

**Connections.** Each record is in exactly one group, by its state:

| Group | Meaning |
|---|---|
| Confirmed and active | The state is `active` |
| Not finished or not yet confirmed | The state is `pending`. The sign-in may still be open, with nothing to confirm yet. The owner also sees connections that another person has to finish. |
| Needs sign-in again | The state is `reauth_required`. This includes a connection whose renewal is finished but not confirmed. |
| Revoked | The connection was ended and cannot be used |
| Unrecognized records | The record has no usable connection or connector ID, or a state that this version does not know |

A note counts the connections with a finished sign-in that waits for **your** confirmation; they stay in the group of their state.
Signing in again leaves an active connection active until the new sign-in is finished. Then the connection moves to
`reauth_required`, and its access stops until the account is confirmed. The card and the table by connection say so to the
person who signed in. Others see only that it needs sign-in again.

The same card counts connectors: active, degraded, quarantined, in draft (not admitted yet) and revoked. It also counts
the connectors, except revoked ones, whose last test failed. One connector can be in a state and have a failed test. A record
without a usable ID or with a state that this version does not know is counted as unrecognized. Agents cannot use a
draft or quarantined connector, and a degraded one allows reads only.

**Tool review.** A tool is **reviewed** when the owner has saved a policy for it. This does not say that the tool
is safe. A tool without a saved policy is not reviewed, and agents cannot use it. A **quarantined** tool has a policy, so
it also counts as reviewed, but it stays unavailable to agents. Revoked connectors are left
out. Snapshots that wait for review are not counted here; open the connector to see them.

**Agent access.** Active grants in total and for each connection. A grant past its expiry allows nothing and
is counted apart until it is revoked. The table by connection also shows the state of the connection and its grants past
their expiry. A grant works only while its connection is active: an active grant on a connection that needs sign-in
again allows nothing until someone signs in and confirms the account.

**Needs your attention in this project.**

| Item | What it means | What to do |
|---|---|---|
| Runs waiting for an unknown outcome | A run sent a request that can change something, and no definite answer came back. This can be an external tool call, but also another request, such as a campaign submission. | Check the outside service or the campaign list before you ask for the same work again |
| Agents with a wait that was not explained | A run may wait for the same reason, but the host did not say | Read the agent's log |
| Calls with an unknown outcome | The call audit has the outcome `outcome_unknown`: the call may have taken effect | Check the outside service. The record stays after you have checked it. |

Steps that a guardrail refused because the run had read outside content (`tainted_run`) are **not counted**. The agent host
refuses them for the platform's own tools and records them in each agent's log under **Hosted agents**, not in the call
audit. The card says so. There is nothing to approve. If you want the change, check it and make it yourself.

A call that still has the outcome `intent` is not counted. Filter the [call audit](#call-audit) to find those.

**What listing records.** The client sends only GET requests for the overview and the section below it, and neither changes a grant, makes a
decision or calls a connector. Listing connections or pending approvals does have one effect on the server: the control plane then
records approvals and sign-ins whose time has passed as `expired`. They were already refused before that, so this changes only the
record, not what is allowed.

**Limits.** One overview reads the first 200 connections, the tools of 25 connectors, the grants of 25 projects
(the selected one first, 200 grants each) and the newest 200 calls with an unknown outcome. The control plane lists at most
200 hosted agents of a project and does not say when there are more, so with 200 the count of waiting runs says "at least". When more exist or a read failed, the count says "at least" and a note says what is missing.

**When a read fails.** A part that could not be refreshed keeps its earlier values, marked as possibly out of date. A
part that was never read says so instead of showing zero. If the control plane refuses one of the overview's own reads (401, 403 or 404), the
overview is cleared. When it refuses only one connector or the grants of another project (403 or 404), that is noted as not read
instead; a 401 clears everything. In the current clients a 403 to any read on this page also ends the session, which clears the whole page.

**After a change.** The overview asks you to choose **Refresh overview**, which also reads the directory and connections again, after:

- a change on this page, also one made while the overview was loading;
- **Test connection**, whether it succeeded or not, because a test can change the state of the connector, its last handshake and which tools are quarantined;
- a command that failed without a definite refusal, such as one whose reply was lost. It may have been applied.

### Refresh

**Refresh connections** and **Refresh overview** both read the directory, the connections and the overview again. The
connections are read once for their cards and for the overview, so both show the same states. The two buttons differ only when the
directory cannot be read: **Refresh connections** still reads the connections, while **Refresh overview** keeps the earlier ones, marked as
possibly out of date. One failed read does not stop the others, with two exceptions: the tools are read only when the
directory could be read, and after a refused read of the directory or the connections (401, 403 or 404) nothing more is read for the overview.

When the directory or the connections cannot be read, their cards and the overview both keep the last list that was read,
also when that list is newer than the rest of the overview. The note that something was changed on this page stays until a refresh reads everything.

### Needs attention

The **Needs attention** button is above the overview and above the connections. Both buttons switch the same filter. The count
above the overview covers everything in this table; the count above the connections covers only connections.

| Shown | Not shown |
|---|---|
| Connections in the state `pending`: the sign-in is not finished, or the account is not confirmed | Revoked connections, also when a sign-in was left open |
| Connections in the state `reauth_required`, which need sign-in again or a confirmation | Active connections with nothing to confirm |
| Active connections with a finished sign-in that waits for your confirmation | |
| Runs in this project that wait for an unknown outcome | Runs that wait for another reason |
| Calls in this project with an unknown outcome (root owner only) | Calls with any other outcome |

With the filter on, the overview shows only these items, and the other connection cards are hidden. **Show everything** brings
the rest back. The filter sends nothing and changes nothing. The connections are highlighted, with the reason in words, also when the filter is off.
A run that waits because of an external call can be counted twice: once as a run and once as a call.

The filter stays on when you refresh. It is switched off when you change the project or the connection to the control plane.

For an enrolled person the calls are left out, so the count above the overview says **incomplete** and a note gives the reason, unless nothing is registered.

The page says **Nothing needs attention** only when everything was read in full and is current. Otherwise the count says
**incomplete**, or **not known** when nothing could be read, and a note gives the reason: a read that failed or was refused, an
older value (also of the directory), more records than one overview reads, a record that was not recognized, an agent whose host has not
reported lately or did not explain a wait, or a change on this page since the last full read.

The overview never shows arguments, results, digests or the metadata of sealed secrets. Names and IDs are shown as plain text.

### Scope posture & recent activity

This section is directly below the overview. Mobile has it as a card that counts by the same rules; see
[Scope posture & recent activity on Mobile](#scope-posture--recent-activity-on-mobile) for what differs. The rest of this part
describes desktop and web.

The section answers three questions about the **selected project**: what may agents do now, what waits for a decision, and how
did recent external calls end? It sends only GET requests, and it shows only counts, connector IDs and times. Listing the pending
approvals also lets the control plane [record what has lapsed](#overview).

**Scope of active grants.** An active grant is neither revoked nor past its expiry.

| Line | Meaning |
|---|---|
| Read-only, Can write or do more | Active grants by the most they may do. The second group covers the effect classes `write_idempotent`, `write_external` and `destructive_or_financial`. The two add up to the active grants. |
| Of these, destructive or financial | Grants that allow irreversible, administrative or paid changes |
| Allow unattended use | Grants that an agent may use while nobody is directing the run |
| Connection not active, so nothing is allowed now | Active grants whose connection is, for example, waiting for a sign-in. They work again once the connection is active. |
| Expire within 7 days | Active grants that end soon |
| Past their expiry, not revoked | These allow nothing and are not in the lines above |

**Active grants by connector** opens a table with the connector IDs. These are limits, not a record of use: tool approvals and stricter
project, agent or connector limits still apply.

**Pending tool approvals** counts the calls that wait for a decision. Decide them in **Hosted agents**, under
[Pending MCP tool approvals](#pending-tool-approvals).

**Recent external tool calls** counts the newest calls in the audit by how they ended: allowed and completed, refused, failed, outcome unknown, or
started with no result recorded. **Latest activity** is the newest start or end among them. The
[call audit](#call-audit) has the single calls.

**Who sees what.** The root owner sees everything. An enrolled person sees only the grants they gave and the requests that only they can decide.
The call audit covers everyone in the project, so neither this section nor the overview requests it for an enrolled person, and both say so.

**Limits.** One read covers the newest 200 grants, 200 pending requests and 200 calls. When there are more, the counts say "at least" and a
note says so. An older control plane may not say whether there are more; then a full page counts as incomplete. Records
that are not recognized are counted apart and never added to a line above.

**When it is read.** Together with the overview: when the page opens and when you choose **Refresh overview** or **Refresh connections**. After a
change on this page it asks you to refresh. With no connector and no connection, nothing is requested. The **Needs attention** filter does not change this section.

| What happened | What the section shows |
|---|---|
| A part could not be read, for example because of a timeout, a lost connection or HTTP 408, 429 or 5xx | The other parts as usual. The failed part keeps its last values, marked as possibly out of date, or says that it could not be read |
| The control plane refused one of this section's reads (HTTP 401, 403 or 404) | The whole section is cleared and says so. The overview stays if only this section needed that read and the answer was a 404. A 401 or 403 also ends the session, which clears the whole page |
| The control plane refused one of the overview's own reads | Both are cleared |
| You changed the project, or a newer refresh began | An answer that arrives late is dropped |

It never shows account labels, names of people, tool names, arguments, results, digests or credentials.

### The overview on Mobile

The **MCP connectors** screen of the mobile app has a card with the same name, **MCP Connector Hub: health and status**,
above the connectors and connections. It sends only GET requests, with the same
[effect on lapsed records](#overview) as on desktop and web. States and unknown outcomes are counted by the same rules as on
desktop and web. These things differ:

| | Desktop and web | Mobile |
|---|---|---|
| Grants | Up to 25 projects, with a table by connection | The selected project only, as active and past their expiry, without a table by connection |
| Tool review | Reviewed, not reviewed and quarantined tools | Not counted. Open a connector to see its tools. |
| **Needs attention** | Connections, waiting runs and calls | Also degraded and quarantined connectors, connectors whose last test failed, and expired grants |
| No project selected | Nothing is requested | Connectors and connections are still counted. The card asks you to select a project for the rest. |
| Refresh | Only when you choose it | Also by itself, see below |

**Who sees what.** The owner sees all five parts: connectors, connections, grants in this project, runs waiting for an
unknown outcome, and calls with an unknown outcome. An enrolled person sees their own personal connections, the grants on
them, and the waiting runs. The app does not request connectors or the call audit for them, and the card says that only the
instance owner sees those. For any other identity the screen shows an explanation, and nothing is requested.

**Needs attention on Mobile.** The button on the card filters the card and both lists below it. It sends nothing. **Show
everything** brings the rest back. The number adds up:

- connectors that are degraded or quarantined, or whose last test failed. A connector counts once. Drafts and revoked connectors do not count;
- the same connections as [on desktop and web](#needs-attention);
- grants in this project that are past their expiry and not revoked. With the filter on, the card names the first 20 with agent, connector, expiry and grant ID, and says how many more there are;
- runs that wait for an unknown outcome, and calls with an unknown outcome. One external call can be counted as both.

With the filter on, the card also keeps a part that could not be read or refreshed. The reason is shown on each connector
and connection in words, also when the filter is off. The filter stays on when the card is read again and when you come back to the
screen. It is switched off when you change the project or the session ends.

The card says **Nothing needs attention** only when every part was read in full and is current. Otherwise the button says
**incomplete**, or **not known** when nothing could be read, and the card gives the reasons. For an enrolled person, and while no
project is selected, it never says **Nothing needs attention**, because some parts are left out.

**When it is read.** The card and the lists are read together when you open the screen, when you choose **Refresh
overview** or pull the screen down, and at the app's **Refresh interval**, unless that is **Off**. The connectors and connections are requested
once for both. When you come back to the screen, the earlier content shows at once, marked as read earlier, until a new read has ended.
After you revoke a connection or a grant in the app, or a revocation may have been applied, the card says so until a later read
has counted everything.

**Limits.** One read covers at most 1,000 connections, 1,000 grants of the selected project, 200 hosted agents and the newest
200 calls with an unknown outcome. When more exist, or may exist, the count says "at least" and a note says what is missing.
With 200 agents it always says so, because the control plane does not say when there are more.

| What happened | What the card shows |
|---|---|
| Everything was read in full | **Everything on this overview was read.** |
| Every part answered, but more exists than was read, or a record was not recognized | **Every part answered, but some counts may be too low or some records were not recognized.** |
| A part could not be read, for example because of a timeout, HTTP 408, 429 or 5xx | The other parts as usual. The failed part keeps its last values, marked as possibly out of date, or says **Not known** if there are none |
| Nothing could be read, and there are no earlier values | **The overview could not be read. Refresh to retry.** |
| The control plane refused any of the card's reads (HTTP 401, 403 or 404) | The whole card is cleared at once and says that a read was refused. A later read that is allowed fills it again. A 401 also ends the session |
| The read was cancelled, for example because the app went to the background | The card stays as it was, also when some parts had answered. If it was the first read, the card still says that it is reading. A refusal that had already arrived still clears it |

When the connectors or connections cannot be read, their lists also show the failure. After a timeout, a lost connection or HTTP 408, 429 or 5xx, the
screen keeps trying at growing intervals. After any other failure of these two lists, such as a refusal, it stops refreshing by itself
until you refresh it. A failure of only the grants, runs or calls does not stop it.

### Scope posture & recent activity on Mobile

Directly below the overview card, the **MCP connectors** screen has a read-only card, **Scope posture & recent activity**. It counts
grants, pending approvals and recent calls of the selected project by the same rules, limits and words as
[on desktop and web](#scope-posture--recent-activity): the newest 200 of each, and grants that expire within 7 days. It shows only
counts, connector IDs and times. Tap **Active grants by connector** to open that list.

It is read together with the overview: when you open the screen, when you choose **Refresh overview** or pull the screen down, and at the
**Refresh interval**. The grants and connections that the overview reads are used for both cards, not requested twice. The **Needs attention**
filter does not change this card. These things differ from desktop and web:

- With no project selected, nothing is requested for this card, and it asks you to select one.
- With no connector and no connection, the project is still read, and the card shows what was found.
- The overview can follow up to 1,000 grants, while this card counts only the newest 200. With more than 200, the two cards can
  show different numbers, and this one says "at least".
- To decide a request, open **Agents**, then **Pending tool approvals**. To see single calls, open a connector.

An enrolled person sees only the grants they gave and the requests that only they can decide. The call audit is not requested for them,
and the card says so.

| What happened | What the card shows |
|---|---|
| A part could not be read, for example because of a timeout, a lost connection or HTTP 408, 429 or 5xx | The other parts as usual. The failed part keeps its last values, marked as possibly out of date, or says that it could not be read |
| The connections could not be read | The grants are judged by the connections read earlier, with a note, or the card says that their state is not known |
| The control plane refused the pending approvals or the recent calls of this card (HTTP 403 or 404) | This card is cleared at once and says so. The overview stays |
| The control plane refused one of the overview's reads (HTTP 403 or 404) | Both cards are cleared |
| HTTP 401 to any of these reads | The session ends, which clears everything |
| The read was cancelled, for example because the app went to the background | Both cards stay as they were. A refusal that had already arrived still clears |
| You changed the project, the session ended, or a newer read began | An answer that arrives late is dropped |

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
  | Approval rule | When a person must approve: `default` (follows the project's involvement level) or `relaxed` |
  | After an unknown outcome | The idempotency mode: how a call is treated when nobody knows whether it ran |

  A tool can also be marked `quarantined` or `disabled`.
- **Snapshots:** every recorded version of the server's tool list, newest first, with its status, digest,
  time and reviewer.

### Policy overrides

Change a tool's effect class or approval rule, then choose **Save policy**. The rule `always` is not offered,
because the control plane refuses it.

- **Stricter** changes, such as raising the effect class, are sent directly.
- **Looser** changes, such as lowering the effect class or relaxing the approval rule, open a dialog
  that shows both values and requires a confirmation. A change that is stricter in one field and looser
  in the other counts as looser, and so does one the page cannot compare.

Lower a class only if the account behind the connector really cannot do more than the lower class
describes. The server's description of a tool is not evidence of that.

### Drift review

When a server changes its declared tools, the new snapshot waits as `pending_review`. The page compares
it with the last approved snapshot, field by field: subject, field, before and after. Added, removed and
duplicate tools have their own rows, and so does each host added to or removed from the server's TLS host set.
Without an approved snapshot, everything is shown as new.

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

To see only the ones that wait for a person, choose [**Needs attention**](#needs-attention).

Each card also shows the external account label, connector, state, granted scopes and secret expiry.
Prefer a service account with narrow scopes.

### Register a connection without a sign-in

For a connector whose sign-in method is `none` or `static_token`, on desktop and web. Only the root owner
sees these controls. An enrolled person sees a note instead, and their client sends neither request. The control
plane does not list these connections for them.

1. Under **Connections**, open **Register a connection without a sign-in** and choose a connector. Only
   `active` and `degraded` connectors are listed.
2. Choose whose account it is and enter an **Account label**. The label is your own statement; the server
   is never asked. A custom connector takes a service account only. The account SHA-256 and the granted
   scopes are optional notes.
3. For a `static_token` connector, also enter the metadata of the sealed token: secret version, KEK ID,
   sealed blob SHA-256 and, optionally, its expiry with a time zone. **Never enter the token.** No field
   takes one. Such a connection is a record only, because the broker does not open sealed tokens yet
   ([why](mcp-connector-hub.md#register-a-connection-without-a-sign-in)).
4. Choose **Register connection**. The card shows `pending`, and nothing can be granted on it.
5. On the card, choose **Confirm connection** and type the account label. It is sent as you typed it.
   Upper and lower case count; the control plane ignores only spaces at either end. Another label is
   refused with `external_account_mismatch`, and the connection stays pending.

If no answer arrives, choose **Refresh**, then submit the same form again. While you stay connected, the
repeated request carries the same command key, so it cannot register a second connection. After you
reconnect, the key and the form are gone: look for the connection in the list before you register again.

### Connect an account by OAuth

1. Open an admitted catalog connector that uses OAuth and choose **Connect a service account** or
   **Connect as yourself**.
2. The provider's sign-in page opens: in a separate window of the desktop app, or in the same tab from
   the web interface. The sign-in uses OAuth with PKCE. The address is opened only if it matches the
   authorization endpoint pinned in the connector record; otherwise it is refused and nothing opens.
3. Sign in there. A copy of the address opened in another browser cannot finish the sign-in. The page you land on never says whether sign-in succeeded.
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

1. Under **Grant connection to agent**, enter the principal ID of an agent that is enrolled in the project, and
   choose the project.
2. Choose **Exact tools** and tick them, or choose one **Tool class**. The list holds the connector's tools that
   have a saved policy, under the names the agent sees. A class is one of the four effect classes; it covers every
   enabled tool in it, including ones enabled later. Exact tools are safer.
3. Set the ceiling (**Most it may do**), calls a day (1 to 100000) and expiry.
4. Choose **Review grant**. A plain-language summary says which agent may use which tools in which project,
   the most it can do, until when, and as whom it acts. For a personal connection, it warns that what the agent
   reads can appear in run logs and reports that others in the project can see. It also names chosen tools
   that are above the ceiling, disabled or quarantined, because calls to them are refused.
5. Read it, then choose **Create this grant**. Editing the form discards the review.

| Limit | Value |
|---|---|
| Expiry | 1 to 365 days; at most 30 for a personal connection |
| Unattended use | Read-only grants only |
| Personal connection | Never `destructive_or_financial`; only its owner can grant it |

These are all the terms the control plane accepts. A grant has no field for a note, and no "always" option; only
a revocation takes a reason.

**Who can grant.** Only the root owner can grant a service account. A personal connection can be granted only by
its own person, not even by the root owner. An enrolled person sees only their own personal connections and their
grants, with a note that says so. Where a connection cannot be granted, the page says why instead of showing the form.

**If no answer arrives**, choose **Refresh**, open **Show grants** and look for the grant. If it is missing, enter
the same terms and review them again. While you stay connected, this repeats the first request with the same expiry
and command key, so it cannot create a second grant. Revoking a different grant does not change that. Different terms, or
the same terms after a confirmed answer, a refusal of the first attempt, the end of the expiry or the revocation of that
grant, are a new request with a new key. If the first attempt had no answer, a later refusal does not settle it, and
the page keeps repeating the first request. After you reconnect, the key is gone: check the table before you grant again.

A grant cannot be edited. To change it, revoke it and create another. **Revoke grant** needs a reason of at most 500
characters and does not undo calls that already ran. The root owner can revoke any grant, and an enrolled person those on
their own connections. A grant past its expiry stays in the table, marked `expired`, until it is revoked. Tool approvals and stricter project, agent or connector limits still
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

Only the root owner can read the call audit, because it covers everyone in the project. On desktop and web, an enrolled person
sees a note that says so in place of the form, and the app sends no request for it. The control plane refuses such a request from any
client with 403 `forbidden`, also when it filters for the person's own calls. If another person takes over the page, or the same
person gets another role, the calls that were shown are cleared.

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

**Desktop sign-in window.** The window has its own in-memory session, separate from your browser and
from the app. It holds the cookie that ties the sign-in to the app and is cleared when the window closes, so
you sign in to the provider afresh each time. It follows HTTPS addresses only, plus the sign-in's own loopback
addresses, opens no pop-ups and shows the current host in its title. A provider that refuses embedded windows
or needs a pop-up works only from the web interface.

**Sign-in addresses.** The app reads the pinned authorization endpoint from the connector record itself. The
scheme, host and port of the address must match it. The web interface accepts HTTPS only. The desktop also accepts plain HTTP when the pinned endpoint is on loopback.

**Web sign-in callback.** The provider returns the browser to `/mcp-oauth/callback` on the
[web interface](web-interface.md) server. This route:

- is unauthenticated, because the provider's redirect does not carry the strict session cookie. It is bound
  to the sign-in by the one-time `state` value and to the browser that started it by an `HttpOnly`
  cookie. The control plane checks both. Without the cookie, nothing happens and the sign-in stays usable in
  the right browser;
- forwards only `state`, `code` and that cookie. Missing, repeated, malformed or oversized values are refused;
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
| Health overview and **Needs attention** | Yes | Yes, [with differences](#the-overview-on-mobile) |
| [Scope posture & recent activity](#scope-posture--recent-activity) | Yes | Yes, [with small differences](#scope-posture--recent-activity-on-mobile) |
| Approve or deny one exact pending call | Yes | Yes |
| Revoke a connection or grant | Yes | Yes |
| Register, test, admit or revoke a connector | Yes | No |
| Start or confirm an OAuth sign-in | Yes | No |
| Register or confirm a connection without a sign-in | Yes, the root owner only | No |
| Create a grant | Yes; a service account only by the root owner | No |
| Change tool policy | Yes | No |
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
| "Refused (external_account_mismatch)" | The label you typed is not the recorded one. Check the card and type it again. |
| "Refused (invalid_record)" | The connector's stored address, allowed hosts or approved snapshot is malformed or changed since registration. Do not work around it; find out what changed. |
| "Refused (mcp_state_conflict)" | The record is no longer in a state that allows this: a connector is out of use, a connection no longer waits for this step, or a tool call or snapshot was already decided. Refresh and check it. |
| "Refused (connection_not_active)" | Only an `active` connection can be granted. Confirm it, or use another. |
| "Refused (tool_not_allowed)" | The connector has no tool with a saved policy under that name. Refresh and choose again. |
| "Refused (grant_invalid)" | The terms do not fit together, such as an expiry that is too late for a personal connection. Review them again. |
| "Refused (delegator_mismatch)" | Only the person a personal connection belongs to can grant it. |
| "Refused (grant_revoked)" | Someone has already revoked this grant. Refresh. |
| "Command outcome is unknown" when granting | The grant may exist. Stay connected and follow the steps under [Grants](#grants) for a missing answer. |
| "Control request failed (404)" when granting | The agent is not enrolled in the chosen project, or its credential was revoked. Check the principal ID and project. |
| No account to confirm after signing in | Refresh connections. If it is still missing, the sign-in was cancelled, expired or refused, was finished in another browser, or began before an upgrade. Start again. |
| The callback page returns 429 | Wait a minute, then start the sign-in again. |
| "This request is no longer current", or "Review the grant again" | The page or project changed after you opened the review. Open it again and re-read it. |
