# Setting up a GPU host for `docker-gpu-v1`

> **Status: governed GPU runtime: unit-tested, not proven on a real host.**
> The tests use fakes: no Docker and no GPU. A pass of the live check in
> [step 7](#7-run-the-live-check) with `--run` proves the container profile on that host, with the
> number of GPUs used. A dry run does not count. The live check uses a synthetic input, with no
> control grant, input attestation or systemd unit. The runtime counts as proven end to end only
> after a governed GPU stage has also run through control and the poller.

`docker-gpu-v1` lets a self-hosted worker run an approved stage in a container with GPUs. The
operator decides which GPUs may be used and how large the container is. Every path, id, UUID and
digest below is a placeholder. The examples assume the worker runs as the user `tessera`.

## What the runtime does

For each GPU stage, the worker:

1. stages the inputs and reserves free GPUs from the operator's allowlist;
2. reports the input digests, the GPUs and the image digest to control, and stops if control does
   not accept the report;
3. creates the container without starting it, and compares `docker inspect` with what it asked for;
4. removes the container if anything checked differs, and otherwise starts it;
5. after a confirmed stop, deletes the staged inputs and releases the GPUs.

The container has no network, a read-only root filesystem, no added capabilities and a non-root
user. `/work` is a memory-backed scratch directory mounted `noexec`.

| The plan controls | The operator controls |
|---|---|
| `runtime`: `docker-gpu-v1` | which GPUs may be used (`gpu_devices`) |
| `gpu_count`: 1 to 8, required | CPUs, memory, process limit, shared memory, `/work` size |
| the command and the image pinned by digest | which images the worker accepts (`allowed_images`) |
| the registered seed, if any (`gate_evidence.seed`) | the reservation directory |
| a scratch request, up to the operator's limit | which provider lists the runtime, and its custody tier |

A plan cannot name a GPU, set an environment variable or declare egress. `docker-gpu-v1` works only
with the `local-cpu` execution profile, and never for an image build. The worker sets exactly four
variables: `PYTHONHASHSEED=0`, `CUBLAS_WORKSPACE_CONFIG=:4096:8`,
`NVIDIA_DRIVER_CAPABILITIES=compute,utility` and `TESSERA_STAGE_SEED` (0 when the plan registers no
seed). Variables built into the image also apply.

## 1. Prepare the host

You need:

- a Linux host with at least one NVIDIA GPU;
- a current NVIDIA driver, with `nvidia-smi` on the worker's `PATH`;
- Docker, usable by the worker's user;
- the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html),
  configured for Docker;
- a Tessera source checkout with its Python environment. The live check is a script in the source
  tree.

Tessera does not enforce a minimum driver, Docker or toolkit version. Record the versions you use.

Check as the worker's user, not as root:

```sh
sudo -u tessera nvidia-smi
sudo -u tessera docker version
```

**If the worker runs under systemd:** the example unit
[`tessera-development-poll.service`](../../deploy/systemd/tessera-development-poll.service) sets
`PrivateDevices=yes`. This is expected to hide the GPU device files from the worker's own
`nvidia-smi`; it is not yet verified on a real host. Add a drop-in with
`systemctl edit tessera-development-poll.service`:

```ini
[Service]
PrivateDevices=no
```

The live check runs outside the unit, so it cannot find this problem. After the change, confirm with
one GPU stage run under the unit. If it still fails, check the unit's other hardening.

## 2. Add the runtime to the provider entry

In the [provider file](../campaign-providers.md#the-provider-file), list `docker-gpu-v1` on the
self-hosted instance:

```json
{
  "self_hosted": [
    {
      "id": "gpu-host",
      "worker_principal_id": "<worker-principal-id>",
      "runtimes": ["docker-cpu-v1", "docker-gpu-v1"],
      "max_scratch_bytes": 4294967296,
      "custody_tier": "operator_host"
    }
  ]
}
```

- `runtimes` defaults to `["docker-cpu-v1"]`, so GPU stages need this change.
- `max_scratch_bytes` is the most scratch a plan may request (default 64 MiB). Keep it no larger
  than `work_tmpfs_bytes` in the GPU profile, or the worker refuses what control accepted. The limit
  also applies to CPU stages on the same entry, which the worker checks against the poller's own
  `max_scratch_bytes` (also 64 MiB by default). Keep that equal too (see
  [self-hosted provider](../campaign-providers.md#self-hosted-provider)), or use a separate instance
  for GPU stages.
- Control reads the file at start. Restart `tessera serve` after a change.
- Listing the runtime only allows placement here. Control does not check that the worker has a GPU
  profile.

Enrolling the worker and its poller is described under
[self-hosted provider](../campaign-providers.md#self-hosted-provider).

### Custody tiers and licensed inputs

`custody_tier` says who runs the machine. It decides whether licensed inputs may be used there.

| Tier | Meaning | Licensed inputs |
|---|---|---|
| `operator_host` (default) | your own machine | allowed by the tier check; no licence policy is read |
| `operator_dedicated` | a rented single-tenant machine that only you administer | allowed only if every licensed label has an owner-approved policy that names this tier |
| `third_party_shared` | any third party, such as Salad | refused, unless every licensed label has an owner-approved policy that names this tier |

A self-hosted entry accepts only the first two. Tessera does not verify the claim, so mark a rented
machine honestly.

For `operator_dedicated`, each label's [licence policy](../platform-storage.md#licence-policies)
must contain:

```json
"compute_tiers": ["operator_host", "operator_dedicated"]
```

`operator_host` must always be in that list. A policy without `compute_tiers` allows only
`operator_host`. A missing or revoked policy is a refusal.

The tier does not replace other rules. The [provider trust](../provider-trust.md) file still decides
which data classes the worker may receive, under the instance's own `id` (`gpu-host` here). Its
[licence label limits](../license-labels.md#limit-a-provider) also still apply.

## 3. Write the GPU profile

List the host's GPUs:

```sh
nvidia-smi --query-gpu=uuid --format=csv,noheader
```

Create `/etc/tessera/gpu-profile.json`. Every field is required, and unknown fields are refused:

```json
{
  "gpu_devices": ["GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"],
  "cpus": 8,
  "memory_bytes": 34359738368,
  "pids_limit": 512,
  "shm_bytes": 8589934592,
  "work_tmpfs_bytes": 4294967296,
  "reservation_directory": "/var/lib/tessera/gpu-reservations"
}
```

| Field | Type and bounds | Meaning |
|---|---|---|
| `gpu_devices` | list of 1 to 64 unique strings: `GPU-` followed by 1 to 64 letters, digits or hyphens | the only GPUs a stage may get, handed out in this order |
| `cpus` | integer, 1 to 512 | CPU limit per container |
| `memory_bytes` | integer, 32 MiB (33554432) to 64 GiB (68719476736) | memory limit per container; no extra swap |
| `pids_limit` | integer, 16 to 4096 | process limit per container |
| `shm_bytes` | integer, 1 MiB (1048576) to 64 GiB | size of `/dev/shm` |
| `work_tmpfs_bytes` | integer, 1 MiB to 64 GiB | size of `/work` |
| `reservation_directory` | absolute path | private directory that records which GPUs are in use |

- `shm_bytes + work_tmpfs_bytes + 64 MiB` must not exceed `memory_bytes`, because both areas use
  the container's memory.
- The limits apply to each container, not each GPU. They are not compared with the host's memory, so
  leave room for everything that can run at once.
- For GPU stages these values replace the poller's `memory_bytes` and `scratch_bytes`.
- List whole GPUs. MIG device names (`MIG-...`) are refused.

Give the file to the worker's user and make it private:

```sh
sudo chown tessera:tessera /etc/tessera/gpu-profile.json
sudo chmod 600 /etc/tessera/gpu-profile.json
```

The worker requires a regular file, not a symlink, owned by its own user, not writable by group or
others, and at most 64 KiB. Mode 600 is the recommended setting.

## 4. Create the reservation directory

```sh
sudo install -d -m 700 -o tessera -g tessera /var/lib/tessera/gpu-reservations
```

It must be a real directory with mode exactly 0700, owned by the worker's user. The worker creates it
if it is missing and it may write to the parent.

All workers on the host must use the same directory. Otherwise two stages can get the same GPU. The
workers must also run as the same user, because the directory has one owner.

If a worker crashes, its reservation stays. Another stage can take the GPU only after the
reservation expires and Docker shows that the old container is not running. Do not edit the database
in this directory to free a GPU.

## 5. Point the worker at the profile

Set the variable in the worker's environment. The example systemd unit reads
`/etc/tessera/development-poll.env`:

```sh
TESSERA_GPU_PROFILE_FILE=/etc/tessera/gpu-profile.json
```

Then restart the worker:

```sh
sudo systemctl restart tessera-development-poll.service
```

Code that builds a `DevelopmentWorkerConfig` can set `gpu_profile_file` instead, and that value wins
over the variable. It is not a key of the poller's JSON file, which refuses unknown keys.

| Setting | Result |
|---|---|
| neither is set | every GPU stage is refused with `gpu_runtime_not_configured`; CPU stages still run |
| set, and the file is valid | GPU stages can run |
| set, but the file is missing or invalid | **every** grant on this worker fails, including CPU stages |

The poller reads the file again for each grant, so check each edit with a dry run (step 7).

With a missing or invalid file, the poll cycle fails when it reaches a grant, before the grant runs.
The log shows a `step_error` line with `"error_class": "DevelopmentWorkerError"`, and
`consecutive_errors` rises in the health file (`--health-file`). This is not counted as a grant
failure, so it repeats every cycle until the file is fixed.

## 6. Pull an image by digest

The live check and the worker never pull an image. Pull it once yourself. It must be an image into
which the toolkit can put `nvidia-smi`, for example an `nvidia/cuda` base image:

```sh
docker pull nvidia/cuda:<tag>
docker image inspect --format '{{index .RepoDigests 0}}' nvidia/cuda:<tag>
```

The second command prints `nvidia/cuda@sha256:<digest>`. Use that full value, not the tag.

Do the same for each image your GPU stages use. Add those images to `allowed_images` in the poller
config, or the poller ignores their grants. The poller reads its config only at start, so restart it
after changing `allowed_images`.

## 7. Run the live check

The check runs one small container through the worker's own Docker code. It uses a synthetic input:
no control grant, licensed data or paid provider is involved. Run it from the source checkout, as the
worker's user, with the project's Python. Set these once in a shell of that user:

```sh
umask 077
IMAGE='nvidia/cuda@sha256:<digest>'
PROFILE=/etc/tessera/gpu-profile.json
FIXTURE=/var/lib/tessera/gpu-live-check/gpu_docker_inspect.json
```

`--fixture` keeps the recorded file out of the checkout until you have reviewed it. Without it, the
script writes to `tests/fixtures/gpu_docker_inspect.json`.

Create the fixture's directory first, from an account that can use `sudo`:

```sh
sudo install -d -m 700 -o tessera -g tessera /var/lib/tessera/gpu-live-check
```

The script writes the fixture only after the container has passed and been removed. If the worker's
user cannot write there, the real run ends as `FAILED` with exit status 1 and records nothing.

**Dry run first.** It starts nothing:

```sh
python scripts/gpu_runtime_live_check.py \
  --profile "$PROFILE" --image "$IMAGE" --gpu-count 1 --fixture "$FIXTURE"
```

A good dry run prints a line that starts with `Dry run: would start one container of` and exits 0. It
checks only the arguments, the profile file and whether the fixture already exists. It does not check
that the GPUs exist, that the image is present, that Docker works, that the reservation directory is
usable or that the fixture's directory is writable.

**Then the real run:**

```sh
python scripts/gpu_runtime_live_check.py --run \
  --profile "$PROFILE" --image "$IMAGE" --gpu-count 1 --fixture "$FIXTURE"
echo "exit status: $?"
```

It reserves a GPU, creates the container, checks it, starts it and waits up to 60 seconds. Inside,
`nvidia-smi` must list exactly the reserved GPUs. The script then removes the container, releases the
GPU and records the `docker inspect` reply. It shares the worker's reservations, so it needs a GPU
that no stage is using.

| Exit status | Meaning |
|---|---|
| 0 | the dry run was accepted, or the real run passed |
| 1 | the real run failed. This includes a failed GPU reservation before any container exists (missing `nvidia-smi`, bad reservation directory, no free GPU), printed as `FAILED: GPU reservation failed: ...` |
| 2 | refused before any container was created, including a missing or bad argument |

| Output | How to read it |
|---|---|
| `Reserved GPUs:` | UUID, model and driver of each reserved GPU |
| `DeviceRequests expected:` | the GPU request Tessera requires in `docker inspect` |
| `DeviceRequests reported:` | what this Docker reported; it must be the same. `null` means nothing was reported |
| `PASSED: container removed, GPUs released; recorded ...` | everything passed and the fixture was written |
| `FAILED: ...` | something differed or broke; no fixture was recorded |
| `REFUSED: ...` | the inputs do not allow the run |
| `CLEANUP UNCONFIRMED: ...` | the container may still exist; its GPU stays reserved |

After `CLEANUP UNCONFIRMED`, inspect the container it names (`tessera-op-<id>`). Stop and remove it
yourself once you are sure it is the check's container. The reservation can be reused after it
expires, 10 minutes after it was made, and Docker shows the container stopped or gone.

If the expected and reported `DeviceRequests` differ, keep both lines and report them. Do not edit
the code or the fixture to make them match.

### Two GPUs

A run with `--gpu-count 1` does not prove that several GPUs can be reserved together. Docker receives
a list of GPUs in a different form. To prove that, repeat the real run with `--gpu-count 2` on a host
with two GPUs, both listed in the profile and both free. Use another `--fixture` path to keep both
records, or `--overwrite` to replace the first.

## 8. After a pass

1. **Review the recorded file.** It holds the host's GPU UUIDs, temporary paths and the image's
   environment. It is the full inspect reply, so look for other host details too.
2. **Redact a copy** and keep the original private. Give each UUID its own placeholder and use it
   consistently: in `devices` and in the inspect reply's `DeviceIDs`. Replace each mount path
   everywhere it occurs in the file, including `mounts` and the inspect reply's `Mounts` and
   `HostConfig.Mounts`. Do not change any other checked setting.
3. **Copy the redacted file** to `tests/fixtures/gpu_docker_inspect.json`. Never write this file by
   hand: it is evidence of a real run.
4. **Run the targeted tests:**

   ```sh
   python -m pytest -rs \
     tests/test_gpu_runtime_arguments.py \
     tests/test_local_docker_device_requests_refused.py \
     tests/test_custody_tiers.py \
     tests/test_input_attestation.py
   ```

   Without the file, `test_the_recorded_host_inspect_passes_and_its_mutations_do_not` is skipped.
   With it, that test must pass, not skip.
5. **Update the status** at the top of this page in the same reviewed change. State only what was
   proven: the container profile on that host, with one GPU or two. Do not call the runtime proven
   end to end until a governed GPU stage has also run through control and the poller.

## Evidence to keep privately

Keep these with the unredacted fixture, outside the repository:

- the exact command line, its full output and its exit status;
- the reserved UUIDs (`Reserved GPUs:`) and the observed ones. On a pass the script has checked that
  they are equal, and it does not print the observed list;
- the output of `nvidia-smi` and `docker version`;
- the toolkit version, from `nvidia-ctk --version`;
- the image with its digest;
- the Tessera commit, from `git rev-parse HEAD`.

## Troubleshooting

The long-running poller does not print the reason for a failed grant in its log. For a profile
problem, do a dry run as the worker's user: it prints the reason. In the poller, a missing or invalid
profile shows only as a repeating `step_error` with `DevelopmentWorkerError` (step 5), and CPU grants
fail too. Other errors can log the same line.

A `gpu_profile_violation` found right after the container is created is in the `detail` field of
`grants/<grant-id>/result.json` under the poller's `workspace_root`; control receives only the launch
error `container_create_failed`. The poller does not record `gpu_runtime_not_configured` or
`gpu_devices_unavailable` anywhere; only a single-grant `tessera-worker development-run` prints them,
on stderr.

| Code or message | Cause | What to do |
|---|---|---|
| `gpu_runtime_not_configured` | the worker has no GPU profile | set `TESSERA_GPU_PROFILE_FILE` and restart the worker (step 5) |
| `gpu_devices_unavailable` | too few allowlisted GPUs are free and present, or a GPU held by this operation left the allowlist | wait for running stages; compare `gpu_devices` with `nvidia-smi` |
| `gpu_profile_violation` | the created container differs from the request; it was not started | read the text after the code; for `DeviceRequests`, keep the live check's two lines and report them |
| `gpu_stage_requires_no_network` | the plan declares egress for a GPU stage | remove the egress and supply the data as an input |
| `licensed_tier_refused` | an `operator_dedicated` host lacks an approved policy for a label | get a policy approved that names the tier (step 2) |
| `licensed_input_refused` | licensed data was sent to an unregistered provider, or to a shared one without an approved policy for each label | use your own host, or get a policy approved that names `third_party_shared` |
| `input_attestation_mismatch` | control's records differ from the worker's report | do not retry blindly; compare the inputs, image and GPU count |
| `GPU profile file is unavailable.` | the file is missing, unreadable, a symlink or a directory | check the path, and the permissions of its directories |
| `GPU profile file is not private operator configuration.` | wrong owner, writable by group or others, or not a regular file | repeat the `chown` and `chmod` in step 3 |
| `GPU profile file exceeds its bound.` | the file is over 64 KiB | keep only the seven fields |
| `GPU profile file is invalid at <field>.` | that field is missing, unknown or out of bounds | check the table in step 3 |
| `GPU profile file is invalid at profile.` | the JSON is malformed, a UUID is repeated, the reservation path is not absolute, or `shm_bytes` and `work_tmpfs_bytes` do not fit | check the rules in step 3 |
| `The GPU reservation directory must be private 0700 custody.` | wrong mode or owner, or a symlink | recreate it as in step 4 |
| `The GPU reservation directory is unavailable.` | it cannot be created or read | check the parent directory |
| `The host's GPUs could not be read.` | `nvidia-smi` is missing or failed | run it as the worker's user; under systemd, check `PrivateDevices` (step 1) |
| `the image is not on this host; pull it first` | the pinned image is missing; a stopped or inaccessible Docker daemon also gives this message | check `docker version`, then pull the image (step 6) |
| `Docker reply unavailable.` | the `docker` command is missing or did not answer within 60 seconds | check `docker version` as the worker's user |
| `--gpu-count is outside the profile's allowlist` | the count is below 1, above 8 or above the number of listed GPUs | lower the count or list more GPUs |
| `<path> exists; pass --overwrite to replace it` | a fixture is already there | use another `--fixture` path, or `--overwrite` |
| `the container saw GPUs ..., not the reserved ...` | the container saw a different set of GPUs | do not run GPU stages; check the toolkit setup |

## Related pages

- [Campaign providers](../campaign-providers.md)
- [Provider trust](../provider-trust.md)
- [Licence labels](../license-labels.md)
- [Platform storage and licence policies](../platform-storage.md)
