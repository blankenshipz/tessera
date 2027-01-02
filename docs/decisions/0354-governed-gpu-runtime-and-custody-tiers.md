# ADR 0354: A governed GPU runtime on self-hosted workers, and custody tiers for licensed data

## Status

Accepted (v0.160.0). No schema change (stays 103) and no migration. Amends
[ADR 0245](0245-platform-storage.md): its rule that licensed data is computed on only by the
operator's own capacity gains one narrow, owner-approved case. Extends the worker-grant provider of
[ADR 0040](0040-multi-stage-multi-vendor-campaigns.md). Implemented in `tessera_worker.gpu_profile`,
`tessera_worker.cpu`, `tessera_control.input_attestation_report`, `tessera_control.licensed_inputs`
and `tessera_control.licensed_admission`.

No live run on a GPU host is recorded yet. The expected `docker inspect` shape is the documented one,
and a host that reports another shape is refused.

## Context

Self-hosted workers ran CPU containers only, so a GPU stage had to go to Salad. Licensed data may
never go there, so a GPU stage on licensed data had nowhere to run.

An operator may run such stages on a machine of their own or on a rented one. ADR 0245 knew two
cases, the operator's own capacity and third parties. A rented single-tenant machine is neither: only
the operator administers it, but the licence may not allow it.

## Decision

1. **The plan says how many, the operator says which.** A `docker-gpu-v1` stage states `gpu_count`
   (1 to 8). Devices, CPU, memory, processes, shared memory and scratch come from one private file
   on the worker, named by `TESSERA_GPU_PROFILE_FILE`. Without it every GPU stage is refused. The
   provider file must also list the runtime for the instance.
2. **No network, and a check before the start.** A GPU container never has a network. The created
   container is inspected and removed unstarted when a checked field differs from what was asked for.
   `verify_inspect` lists the checked fields; limits outside that list are set but not compared.
3. **One GPU, one operation.** Workers on a host share a reservation database. A reservation left by
   a crash is reclaimed only after its grant's hard expiry and when Docker shows no live container.
4. **The worker states its inputs first.** It reports the staged snapshot, cut manifests, reserved
   GPUs and image to `POST /worker/operations/{operation_id}/input-attestation` before the container
   exists. Control refuses any difference from its own records (`input_attestation_mismatch`). After
   the exit it deletes the inputs and reports that to
   `POST /worker/operations/{operation_id}/inputs-scrubbed`.
5. **An omission is visible.** Control does not block a worker that skips the report. The receipt of
   such an operation says `input_attestation: "missing"`.
6. **Three custody tiers.** `operator_host` may compute on licensed data. `third_party_shared` never
   may, and no setting changes that (`licensed_input_refused`). `operator_dedicated`, set by the
   operator on a self-hosted instance, may only when every licensed label of the inputs has an
   owner-approved licence policy that lists the tier in `compute_tiers`; otherwise the stage is
   refused with `licensed_tier_refused`. (Amended by
   [ADR 0358](0358-owner-approved-shared-compute-and-longer-upload-urls.md): a policy may also list
   `third_party_shared`; without one, shared compute is refused as described here.)
7. **Old policies mean what they meant.** `compute_tiers` is left out of a stored policy when unset,
   so existing policy digests stand, and absent means `operator_host` only.

## Consequences

- A policy names a tier, not a machine. One that lists `operator_dedicated` admits every instance the
  operator marks with that tier. Binding a policy to one machine would be a new contract.
- The tier is the operator's declaration. An unmarked self-hosted instance counts as the operator's
  own host, so a rented machine must be marked.
- Attestations are statements by the worker, checked against control's records. They are not hardware
  attestation, and a dishonest worker could still misreport.
- A daemon whose default runtime is `nvidia` is refused, because that runtime also hands out the GPUs
  an image's own environment names.

## Alternatives considered

- **Let the plan name devices or limits.** Rejected: a plan would then choose host resources.
- **Treat a rented machine as the operator's own host.** Rejected: whether the licence allows it is
  the owner's decision, and it should be on record.
- **Refuse a run that has no attestation.** Not done here: the receipt records the omission instead.
  It can be tightened later.

## Tests

`tests/test_gpu_runtime_arguments.py`, `tests/test_input_attestation.py`,
`tests/test_custody_tiers.py` and `tests/test_licensed_inputs.py`. The opt-in
`scripts/gpu_runtime_live_check.py` checks a real GPU host.
