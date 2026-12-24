# Architecture overview

This page maps the processes, their state and who may talk to whom. [DESIGN.md](../DESIGN.md) is the contract; if this page and DESIGN.md disagree,
DESIGN.md wins. Most services below are optional: a local evaluation needs only the control
service, the desktop and one worker.

## The three planes

```mermaid
flowchart LR
  D[Desktop, mobile app<br/>and owner CLI] --> C[Control service<br/>tessera serve]
  B[Browser] --> V[Web server<br/>tessera_control.web_server]
  V --> C
  M[MCP client agents<br/>tessera-mcp] --> C
  H[Hosted agents<br/>tessera-agents.service] --> C
  P[Delegated approver<br/>tessera-approver.service] --> C
  W[Worker] --> C
  E[Salad executor] --> C
  E --> G[Salad guardian]
  G --> S[Salad API]
  E --> S
  W --> K[Local Docker]
```

- **Clients** (the desktop, the web interface, the mobile app, the `tessera` CLI, MCP servers) send
  commands and show records. They hold no research truth. The desktop and the mobile app connect to
  control directly. A browser goes through the web server, which passes on only an allowlisted set of
  routes and has no database.
- **The control plane** (`tessera serve`) owns revisions, authorization, approvals, budgets,
  events and receipts. It owns the control database. On a Salad host the executor also writes
  attempt and route records to the same database, which is why wide Salad settings need WAL mode
  ([Salad width](operations/salad-width.md)).
- **The execution plane** (workers, the Salad executor and guardian) runs work that was admitted.
  It talks to control over HTTP with its own worker credential. Because the Salad executor opens
  the control state too, offline maintenance stops it as well.

A record in one plane is not proof of an effect in another. An approval does not show that a run
happened, and a requested stop is not a confirmed stop.

## Services

| Process | What it does | Credential | More |
|---|---|---|---|
| `tessera serve` | Control API, campaign runner, stuck-campaign scan, optional scheduled backups | holds the control state; issues credentials | [operator setup](runtime-operator-setup.md) |
| `python -m tessera_control.web_server` | Serves the workspace to browsers, by default at `http://127.0.0.1:8780`, and passes allowed requests to control. Runs from a source checkout | none of its own; each browser signs in with a control credential | [web interface](web-interface.md) |
| `tessera-worker`, `tessera-worker-daemon` | Runs admitted containers on local Docker | worker credential | [worker deployment](worker-deployment.md) |
| `tessera-salad-executor` | Runs admitted Salad campaign stages | worker credential, Salad credential | [campaign providers](campaign-providers.md) |
| `tessera-salad-guardian` | Independent spend limits, stops and output custody for Salad runs | its own Salad credential | [guardian](salad-safety-service.md) |
| `tessera-agents.service` | Hosts named agents and wakes them | one enrolled agent credential, a model key | [hosted agents](hosted-agents.md) |
| `tessera-approver.service` | Asks for approvals under an owner-signed delegation | its own agent credential, which cannot submit | [delegated approver](delegated-approver.md) |
| `tessera-reasoning` | One-shot, manually started model reasoning run | agent credential, a model key | [reasoning runtime](remote-reasoning-runtime.md) |
| `tessera-mcp` | Tool server beside an MCP client | the client's agent credential | [MCP client contract](mcp-client-contract.md) |
| `tessera-a2a-peer` | Reference-only exchange with another agent system | the peer's agent credential | [below](#a2a-peers) |
| `tessera-submit-runner` | Turns submissions a person approved into campaigns | agent credential | [campaigns](campaigns.md#running-the-submit-runner) |
| `tessera-stuck-loop` | Offers stuck-campaign findings to a standing loop | agent credential | [stuck campaigns](campaign-stuck.md) |

Example units are in [`deploy/systemd`](../deploy/systemd/README.md) and
[`deploy/remote-agent-platform`](../deploy/remote-agent-platform/README.md). Installing a unit
file starts nothing.

## State

Each service has its own private directory (mode 0700). Do not share one between services.

| State | Holds | Backed up by |
|---|---|---|
| Control state directory | `tessera.sqlite3`, project objects, operator files such as `research-data.json` | `tessera backup` covers the database and declared objects, not the owner header or operator secrets; see [recovery](recovery.md) |
| Research `data_root` | dated-row logs, raw downloads and cuts | not part of a control backup; use your own copy or a [storage provider](storage-providers.md) |
| Agent host state | run logs, spend and proposals of hosted agents | copy it with the service stopped |
| Worker, executor and guardian state | journals and custody of attempts | keep it; it is the evidence for unresolved work |

## Extension points

Optional packages add features through Python entry points. An installed package is listed; it is
not active until the owner enables or configures it.

| Entry-point group | Adds |
|---|---|
| `tessera.research_modules` | a research module, such as Trading |
| `tessera.research_connectors` | a [research data connector](research-data.md) |
| `tessera.storage_providers` | a place for dated rows, downloads and cuts |
| `tessera.trading.connectors`, `.routers`, `.mcp_tools`, `.cli` | parts of the Trading module, such as its [API, MCP tools and commands](trading-api-and-mcp.md) |

## Who may decide what

- **The owner or an enrolled person** approves campaigns, signs delegations, raises limits, locks
  plans and runs data ingests.
- **An agent** proposes, submits, reads, and reduces or pauses its own work within its scopes. It
  never approves work from its own principal or run tree.
- **A delegation** is a written rule a person signs. The control service applies it and records
  each decision on a receipt.
- **A worker** can act only on an admitted attempt, under a lease.

Approval, admission, custody release, cost settlement and scientific acceptance are separate
decisions. None implies another.

## A2A peers

`tessera-a2a-peer` lets another agent system exchange closed references with Tessera over A2A
1.0.0 (JSON-RPC). It carries no prompts, files or approvals, and a peer's result is marked
`verified: false`. It is a frozen plane: it receives bug and security fixes only.

Install it with the `a2a` extra, for example
`python -m pip install '/path/to/tessera_control-VERSION-py3-none-any.whl[a2a]'`; that also
installs the pinned SDK and the `tessera-a2a-peer` command. Three behaviours matter to operators
and to people who write a sender:

- `-32602` (or a task error) is a refusal. `-32603` means the peer could not decide, for example
  because control was unreachable. Treat it as unknown and retry with the **same** message ID and
  content, which cannot create a second task.
- A peer bearer can read only tasks of the project it was enrolled for.
- Under systemd the peer reads its profile from `LoadCredential=`. A profile it cannot read ends
  the start with exit 78, which the unit does not restart.

The full contract is in [A2A peers](a2a-peer.md).

## Frozen planes

[ADR 0033](decisions/0033-freeze-over-built-planes.md) limits the Kubernetes and minikube
plumbing, Astra, the capability broker, the Salad guardian stack and the A2A peer to bug and
security fixes. The agent and reasoning plane was unfrozen by
[ADR 0082](decisions/0082-agent-loop-anthropic-destination.md). See
[capabilities and limits](implemented-capabilities.md) for what has been demonstrated.
