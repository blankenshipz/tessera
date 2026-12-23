# Compute vendors

A **compute vendor** is an adapter for the API of a company that rents GPUs: what can be
rented, at what price, and how to start, watch, stop and remove one container there. Four
adapters ship: RunPod, Vast.ai, Modal and Lambda Cloud.

It sits one level below a [campaign compute provider](campaign-providers.md). A *provider* is
what a campaign stage names and what the runner calls. A *vendor* knows one company's API and
nothing about campaigns. The design is in
[ADR NNNN](decisions/adr-NNNN-compute-vendor-adapters.md).

## Status

What exists: the adapter contract, the four adapters, the spend gate, receipts, a conformance
suite, and an opt-in operator CLI.

What does not exist yet:

- **No campaign can use a vendor.** There is no campaign provider, API route, MCP tool or
  schema change. An installation that configures nothing behaves exactly as before.
- **No spot launches.** Vast.ai spot offers can be listed; launching one is refused.
- **No live run has been recorded.** The adapters were written against the vendors' published
  API and SDK references and tested against scripted responses. Before the first paid launch, read
  [Limits](#limits) and run the [live check](#command-line) with a small cap.

## The contract

Code calls `tessera_control.compute_vendor_ops`, never an adapter directly.

| Operation | What it guarantees |
| --- | --- |
| `bind_launch` | Derives a 32-hex token from the vendor, attempt reference, launch ordinal and spec, and fixes an absolute deadline. Keep the binding and replay it unchanged on a retry |
| `launch_workload` | Looks the workload up by name, quotes, checks every cap, records the intent, then creates at most one. With `dry_run=True` it sends no mutating request |
| `reconcile_launch` | After an error with `effect_unknown`: returns the workload, or `None` only after two empty reads 30 seconds apart |
| `observe_workload` | One read: normalized state, termination, cost estimate, allowlisted vendor fields |
| `stop_workload` | Ends compute billing. Already stopped and absent are successes with a stated basis |
| `cleanup_workload` | Stops, deletes, then proves absence with two reads. `settled` false means absence was not proved |
| `cleanup_by_token` | Removes every workload carrying the token's name, including a duplicate |
| `enforce_deadline_watchdog` | One watchdog tick: nothing before the deadline, then a full `cleanup_workload` |

A mutating request is never retried. A read is tried at most three times within 15 seconds.

### Deadlines

RunPod and Modal end a workload at its deadline themselves. **Vast.ai and Lambda Cloud do not:**
the process that launched must watch, and a launch there is refused until the operator sets
`allow_caller_watchdog_deadline`.

A watchdog must remove the workload, not just stop it. A stopped Vast.ai instance still pays for
its disk, and a Lambda Cloud machine bills until it is terminated. Call
`enforce_deadline_watchdog` regularly. It returns `None` before the deadline; from then on it
runs `cleanup_workload` and returns the result. Repeat it until `settled` is true, also after an
error. If the watching process dies, the workload keeps running and billing.

### States

`pending`, `provisioning`, `running` and `stopping` are active; `exited`, `failed`,
`interrupted` and `terminated` have ended. A vendor status the adapter does not know is
`unknown`, never an ended state. A state alone is not success: only a vendor-reported exit
code of zero is, and Vast.ai and Lambda Cloud report none.

### Errors

Every failure is a `ComputeVendorError` with a kind, a closed `code`, `retryable` and
`effect_unknown`. No message contains a body, URL, header or secret.

| Kind | Meaning |
| --- | --- |
| `auth` | The credential was rejected or lacks permission |
| `quota_capacity` | No capacity, an account limit, or no balance |
| `rate_limit` | Too many requests; `retry_after_seconds` when the vendor says |
| `transient_transport` | The connection failed; `effect_unknown` when a create may have arrived |
| `invalid_request` | The request cannot be made or was refused as malformed |
| `cap_exceeded` | The spend gate refused |
| `vendor_internal` | The vendor failed or answered with something undocumented |
| `not_found` | The vendor does not know the object |

## Money

A quote is the most a launch can cost: the hourly rate times every second until the deadline
plus the vendor's stop margin, plus disk, plus the operator's `reserve_cents`, rounded up. The
deadline is 15 minutes for provisioning plus the requested runtime. A binding whose deadline is
further away than `max_runtime_seconds` plus those 15 minutes is refused. The gate compares the
quote with each cap in whole cents. There is no tolerance, and an unknown number is a refusal. The first
failing rule names the refusal:

| Order | Refusal | Meaning |
| --- | --- | --- |
| 1 | `rate_unknown`, `exposure_unknown` | The vendor's price could not be read |
| 2 | `quote_stale` | The quote is older than two minutes or is for another spec |
| 3 | `duration_unbounded`, `runtime_cap_exceeded` | No time bound; or the spec, the quoted seconds or the deadline go beyond `max_runtime_seconds` and its allowances |
| 4 | `caller_watchdog_not_allowed` | The vendor enforces no deadline and the operator has not opted in |
| 5 | `cap_missing` | A caller cap is absent or not a whole number of cents |
| 6 | `hourly_rate_cap_exceeded` | Above `max_hourly_rate_cents` |
| 7 | `operator_launch_cap_exceeded`, `per_launch_cap_exceeded`, `per_arm_cap_exceeded`, `remaining_budget_exceeded` | The exposure is above that cap |

An adapter refuses to launch without the gate's unexpired decision for exactly that launch.
After a create, the vendor's reported rate is compared with the quote. If it is higher or
unreadable, the workload is removed and the launch fails with `launched_rate_above_quote`.

Observed cost is an estimate (rate times runtime) and says so. Only RunPod's billing records
give a billed amount.

## Operator file

One JSON file, owned by the service user, mode `0600`, named explicitly on each command. It is
never read implicitly, and an entry is disabled until `enabled` is true.

```json
{
  "schema": "tessera.compute-vendors.v1",
  "vendors": [
    {
      "vendor": "runpod",
      "enabled": true,
      "credential": {"source": "file", "path": "/etc/tessera/compute-vendors/runpod-api-key"},
      "limits": {
        "max_hourly_rate_cents": 300,
        "max_launch_cents": 2000,
        "max_runtime_seconds": 14400
      },
      "settings": {"cloud": "SECURE", "data_center_ids": ["US-TX-3"]}
    },
    {
      "vendor": "vast",
      "enabled": true,
      "credential": {"source": "systemd", "name": "vast-api-key"},
      "limits": {
        "max_hourly_rate_cents": 100,
        "max_launch_cents": 500,
        "max_runtime_seconds": 7200,
        "reserve_cents": 100,
        "allow_caller_watchdog_deadline": true
      },
      "settings": {"geolocations": ["US", "CA"]}
    }
  ]
}
```

| Limit | Meaning |
| --- | --- |
| `max_hourly_rate_cents`, `max_launch_cents`, `max_runtime_seconds` | Required ceilings; they bind on top of the caller's caps |
| `reserve_cents` | Added to every quote to cover charges outside the hourly rate. Default 0 |
| `allow_caller_watchdog_deadline` | Accept a vendor that does not enforce the deadline itself. Default false |
| `allow_unpinned_image` | Accept an image named by tag instead of digest. Default false |

A credential has exactly one source, and nothing else is searched:

- `file`: an absolute path to a file owned by the service user, mode `0600`, not a link.
- `systemd`: a name under `$CREDENTIALS_DIRECTORY` (`LoadCredential=` in the unit).
- `env`: a variable whose name starts with `TESSERA_COMPUTE_`.

These are vendor API keys, not the Tessera service credentials described in
[service credentials](service-credentials.md).

## RunPod

Uses the v2 REST API. A create carries an idempotency key; `stopAt` makes RunPod itself stop
the pod at the deadline, even if Tessera is gone; containers are never restarted; the exit code
is reported.

| Setting | Default | Meaning |
| --- | --- | --- |
| `cloud` | `SECURE` | `SECURE`, or `COMMUNITY` for third-party hosts (reported as `community` trust) |
| `data_center_ids` | any | Where pods may run |
| `allowed_gpu_ids` | any | Exact GPU type ids that may be rented |
| `billing_settle_seconds` | 7200 | How old the last billing bucket must be before its amount is final |

- The quote reads the GPU list price and the container disk price. If either cannot be read the
  launch is refused.
- RunPod answers a create with the same status for "no capacity" and for some invalid
  combinations. Both are `capacity_or_rule_rejected`.
- A minimum vCPU or memory request is refused, because the adapter does not send one.
- A pod whose name, stop time, restart policy, data center or price differs from what was asked
  is removed at once.

## Vast.ai

A marketplace of hosts, usually cheaper, with weaker guarantees:

- **No vendor-enforced deadline.** A launch is only as bounded as the process watching it. Every
  launch is refused until the operator sets `allow_caller_watchdog_deadline`. Whoever launches
  must then run the [deadline watchdog](#deadlines). If that process dies, the instance keeps
  running and billing.
- **Network transfer is billed separately.** `reserve_cents` is the only cover, so an entry with
  a reserve of zero is refused.
- **A stopped instance still pays for its disk.** Only a delete ends billing.
- **No exit code.** Success must come from the workload's own evidence.
- **No idempotency key.** A launch is found again by its label.

| Setting | Default | Meaning |
| --- | --- | --- |
| `require_datacenter`, `require_verified` | true | Host filters; without both, offers are labelled `community` |
| `min_reliability` | 0.98 | The lowest accepted host reliability score |
| `geolocations` | any | Two-letter country codes |
| `allowed_gpu_names` | any | For example `RTX_4090` |
| `max_offers` | 20 | How many offers a search returns |

The API takes environment variables as one string of container flags. A value with a space, quote
or shell character is refused (`env_value_unrepresentable`) rather than escaped. An entrypoint
override is refused too.

## Modal

One GPU Sandbox per launch. Modal has no public REST API, so the adapter uses the vendor's Python
SDK. The SDK is optional and not installed with Tessera: without it, opening the vendor fails with
`modal SDK is not installed` and nothing else changes. Install the `modal` package next to Tessera
to use it.

The credential is a token pair in one value, without spaces or line breaks inside it. Either form
works, and neither half is ever shown:

- `token_id:token_secret`
- `{"token_id":"...","token_secret":"..."}`

| Setting | Default | Meaning |
| --- | --- | --- |
| `app_name` | `tessera` | The Modal app that holds the Sandboxes; the first launch creates it |
| `environment_name` | SDK default | The Modal environment |
| `cpu_cores`, `memory_gib` | 4, 16 | Physical cores (2 vCPUs each) and memory; a launch that asks for more gets more |
| `gpu_rates_usd_per_hour` | none | Your own GPU prices, for example `{"A10": "0.99"}`: positive decimal strings, known GPU types only |

- **Prices are a copied list.** Modal has no price API. The adapter holds the published prices as
  read in December 2026. Check them against the vendor's pricing page, and use
  `gpu_rates_usd_per_hour` when yours differ. A GPU type that is not in the list has no known
  price and is refused.
- **The hourly rate is the whole Sandbox:** the GPUs, plus CPU and memory at the published Sandbox
  prices, times 1.15 or 1.75 when a region is chosen. An operator price replaces only the GPU part.
  CPU and memory are limited to what was priced.
- **The rate check after a launch is weaker here.** Modal does not report what a Sandbox costs.
  The quoted rate is stored on the Sandbox as a tag and read back, which proves that it is the
  Sandbox that was quoted, not what the vendor will charge.
- **Network transfer is billed separately.** Use `reserve_cents` to cover it.
- **Availability is not published.** `available` means only that the type is on sale.
- **The vendor enforces the deadline** through the Sandbox timeout, which can be at most 24 hours
  including the 15 minutes for provisioning. It starts when the Sandbox starts, so a slow image
  build can move the end past the deadline, but not add billed time.
- **The exit code is reported.** A timeout reads as `deadline`, a termination as `stopped`.
- **The cost of an ended Sandbox may be unknown.** The SDK does not document when a Sandbox ended.
  Without that time there is no runtime and no estimate; look at the vendor's own billing.
- **There is no HTTP transport to replace.** Opening the adapter with a `transport` but no `client`
  is refused.
- **Stop and cleanup both terminate.** A Sandbox that has ended costs nothing, stays readable and
  counts as settled once no Sandbox of the same name is active.
- **A create that failed ambiguously** can be found again by name while the Sandbox is active. The
  vendor does not list one that has ended, so launching the same binding again after its Sandbox
  ended starts a second one. Look at the receipts first.
- There is no spot pricing. The disk has a fixed size of 512 GB. The image must be one that Modal
  can build on, which usually means that it has Python.

## Lambda Cloud

Rents whole virtual machines (REST API v1). The credential is one API key, sent as a bearer token.
The adapter starts the container on the machine with a cloud-init `docker run`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `ssh_key_names` | none | **Required to launch.** Names of public keys registered with the vendor, at most 16. The vendor currently accepts exactly one |
| `file_system_names` | none | Existing file systems to attach; they are billed separately and never deleted |
| `region_name` | any | The region to use when a launch names none |

- **No vendor-enforced deadline.** The [deadline watchdog](#deadlines) and
  `allow_caller_watchdog_deadline` are required, as for Vast.ai.
- **Only termination ends billing.** There is no unpaid stop: `stop` and `cleanup` both terminate
  the machine, and its disk is lost.
- **The end of the container is not visible.** The machine stays `running` and keeps billing until
  it is terminated, and there is no exit code. Success must come from the workload's own evidence.
- **Prices are whole cents per hour** for the whole machine, including its disk, and are read from
  the vendor on every quote. Any other value is an unknown price and is refused. There is no spot
  pricing.
- **Rate limits:** about one request per second, and one launch every 12 seconds. A create is never
  retried. If the vendor refuses the read right after a launch for this reason, the new machine is
  terminated.
- **A failed launch often leaves `effect_unknown`.** A machine that must not be kept is terminated,
  but that takes time, and it is reported as removed only when two reads no longer show it. Run
  `cleanup_by_token` or `reconcile_launch` next.
- The estimate starts when the machine first becomes healthy, because the vendor reports no earlier
  time. The quote covers the whole time from the launch.
- The command and environment values are part of the machine's user data at the vendor. A DEL
  character (0x7F), a character outside the Basic Multilingual Plane, such as an emoji, or more
  than 1 MB in total is refused (`user_data_unrepresentable`).

## Receipts

Every step appends a receipt to a chain for its token: `quote`, `cap_refusal`, `launch_plan`,
`launch_intent`, `launch`, `observe`, `stop`, `cleanup` or `error`. Each holds the digest of the
one before it, so an edit or gap is visible; a cut-off end is not, so keep the last digest
somewhere else. The file sink writes `<token>.jsonl` (`0600`) in a `0700` directory.

If the intent cannot be recorded, nothing is launched. If a stop or cleanup receipt cannot be
recorded, the stop or cleanup still happens and the failure is raised afterwards.

| `evidence_class` | Meaning |
| --- | --- |
| `live` | The real HTTPS transport, or the real Modal SDK, made the calls |
| `dry_run` | A launch plan; no mutating call was made |
| `synthetic` | A fake vendor or scripted transport, as in the tests |

Receipts never hold an environment value, credential, URL, header or response body. Vendors echo
the container environment in their status objects, so only a fixed list of fields is kept.

## Command line

```bash
python -m tessera_control.compute_vendor_cli list --config /etc/tessera/compute-vendors.json
```

| Command | Effect |
| --- | --- |
| `list` | Adapters and configuration; no network and no credential read |
| `check --vendor V` | One read with the credential |
| `catalog --vendor V` | GPU offers and prices; filter with `--tier`, `--gpu-id` and `--count` |
| `quote --vendor V --image I --gpu-id G` | The bounded price of one launch |
| `live-check --vendor V --image I --gpu-id G --max-cents C --receipts DIR` | A dry run of one launch |

`live-check --execute` **costs money**: it rents one machine within `--max-cents`, waits up to
ten minutes for it to run, then stops and deletes it, also after an error or Ctrl-C. Exit code 3
and a `NOT SETTLED` message mean removal was not confirmed: remove the named workload by hand.

## Writing an adapter

Implement `ComputeVendorAdapter` from `tessera_control.compute_vendors` and publish the class as
an entry point whose name equals `manifest.vendor_id`:

```toml
[project.entry-points."tessera.compute_vendors"]
"vendor-name" = "my_package:MyAdapter"
```

An installed adapter does nothing until an operator's file enables it, as with
[storage providers](storage-providers.md). It cannot replace a built-in one.

`tessera_control.compute_vendor_conformance` holds the 28 checks every adapter must pass. Give
it a harness that opens your adapter over a synthetic vendor and call `run_checks(harness)`, or
parametrize a test over `CHECKS`. The harnesses for all built-in adapters are in
`tests/compute_vendor_payloads.py`.

## Limits

- These assumptions come from reading documentation and need a live run to confirm: RunPod
  applies `stopAt` during provisioning; Vast.ai's quoted total includes the requested disk; and
  a new Vast.ai instance appears in the list within 30 seconds; Lambda Cloud's default machine image
  has Docker with GPU support ready when cloud-init runs, and its API accepts the `quantity` field;
  and Modal bills a GPU Sandbox no more than the published Sandbox prices.
- A workload found by name on a retry is returned as it is. Its rate is reported but not checked
  against the caps again.
- If the `launch` receipt itself cannot be written, the error is raised while the workload runs.
  The recorded intent and the binding are enough to find and remove it.
- Private registry credentials are not supported.
