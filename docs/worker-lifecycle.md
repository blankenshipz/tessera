# Worker lifecycle

Schema v14 records an owner-approved registry entry for one existing, scoped
worker credential. Registration records the project, approved build identifier
and digest, trust class, region, lifecycle state, and server-recorded heartbeat
metadata. It does **not** verify a cryptographic build attestation or prove any
worker capability.

Only the local bootstrap owner can register, drain, quarantine, or retire a
worker. Worker credentials can send an empty typed heartbeat and read their own
registry status. Every lifecycle command, heartbeat, event, and idempotency
record commits atomically. Reusing a key with different content conflicts.

`ready` workers with a heartbeat no older than 60 seconds may acquire or renew
leases. If the control service recorded that it was itself stalled since that heartbeat, the
stalled time is added to the limit, up to 300 seconds more. `draining`, `quarantined`, `retired`, unregistered, and stale workers
cannot. Existing observations remain attributable while their current worker
credential remains valid; draining and quarantine do not erase history.
Retirement revokes the registered workload credential in the same transaction,
but preserves grants, leases, observations, and exposure for reconciliation.
It also fences every credential-access lease bound to that worker: handle issuance,
local fake-backend resolution, and access-lease renewal recheck the retired
credential/registry state and fail closed.

The registry is metadata admission only. `capability_probe` is a bounded,
read-only synthetic informational probe: it can compare supplied versions,
inspect private roots, canonicalize a declared storage description, and observe
an optional pinned OpenCode version. A passing report explicitly has no
authority, does not verify a cryptographic build or capability attestation, and
does not enable dispatch. For credential-access leases, only schema v21's metadata-only
record and a private in-memory test handle seam are implemented; they have no production secret
backend.

These exist outside the registry, and registering a worker starts none of them:

- **Result acceptance.** `POST /result-checkpoints/{id}/acceptances` records a human's `accept`,
  `reject` or `retract`, and `GET` lists them. It is
  [bookkeeping only](execution-admission.md#bounded-human-result-bookkeeping-schema-v20): every
  record says `scientific_validity=not_assessed` and `provider_success=not_established`.
- **Provider dispatch.** Separate opt-in workers claim admitted work for
  [Kubernetes](execution-admission.md), [ordinary Docker](ordinary-docker-control.md) and
  [Salad campaign stages](campaigns.md#salad-gpu-stage-executor); an operator-configured backend
  drives the [Agent Sandbox](agent-sandbox.md). Each needs its own approvals, target and
  credentials, and this page claims no live result for any of them.
- **Restore.** A restored copy is held: control refuses mutations on it. Restore does not fence
  the original service, its workers or external jobs ([recovery](recovery.md)).

`GET /projects/{project_id}/workers` is a project-scoped read-only discovery
projection for the desktop. It exposes only an opaque registry ID, approved build
metadata, region, lifecycle/revision, recorded freshness, unprobed capability
status, and declared-unverified trust class. It omits workload principals and
credential IDs as well as kubeconfigs, target endpoints, secret references, and
secret values. The projection labels registration as non-scheduling and reports
whether separate new-lease admission is fenced; it never grants, dispatches, or
schedules work.

The Stage 1 native development runner does not enroll itself: it sends this
heartbeat before requesting its one supplied grant lease, then sends distinct
periodic heartbeats on its renewal cadence. Each heartbeat key is durably
recorded before sending; a lost reply replays that key, while a completed beat
gets a new key. A missing, stale, drained, quarantined, or retired registration
therefore blocks it before Docker start. Its credential is read only from a
private file and is never accepted on its command line.

A future Kubernetes worker/operator must attach only to an explicitly identified
target; lifecycle registration cannot adopt an ambient kube context or authorize
cluster bootstrap, provisioning, Secret materialization, or destructive teardown.
Those actions remain separate planned workflows with human approvals.

To run the development worker unattended under a supervisor, see
[worker deployment](worker-deployment.md).
