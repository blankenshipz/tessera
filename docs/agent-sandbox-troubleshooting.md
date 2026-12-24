# Troubleshooting the agent Sandbox

Use this page when a `tessera agent-sandbox` command fails, when the API refuses a Sandbox
request, or when `tessera serve` rejects the Sandbox configuration. For setup and the normal
workflow, see [the agent Sandbox guide](agent-sandbox.md).

## What the command line prints

A failed command prints a fixed line on stderr, followed by one line of guidance:

```text
Sandbox command unavailable or rejected; inspect retained operation state.
Guidance [SBX-CLI-015]: Control refused the command because of the current state or missing evidence. The command line does not receive the detailed reason. Next step: Confirm that control has a Sandbox backend, read the recorded operation state and compare it with the 409 refusals in the troubleshooting guide. Keep the same idempotency key if you retry.
```

The guidance has a stable code, a meaning and a next step. It is always text from the catalog on
this page. It never includes a file path, an address, a credential or the original error text.

A command can also finish with the phase `uncertain` or `cleanup_uncertain`. The result is then
printed on stdout as usual, only the guidance line is printed on stderr, and the exit status is 1.

To print the whole catalog, run one of these. They work offline and need no credential:

```sh
tessera agent-sandbox explain
tessera agent-sandbox explain --json
```

The JSON output has `schema` (`tessera.agent-sandbox.guidance.v1`) and `entries`. Each entry has
`code`, `meaning`, `next_step`, `api_statuses`, `api_details` and `phases`.

### What the guidance cannot tell you

- For a request that control refuses, the command line keeps only the HTTP status, not the
  `detail` text. A 409 therefore gives `SBX-CLI-015`, which covers every row with status 409 under
  [API error bodies](#api-error-bodies).
- `sandbox_evidence_unresolved` hides the specific reason from every client.
- `tessera serve` prints `Sandbox operator configuration or authenticated witness rejected` without a
  code. See [When serve rejects the configuration](#when-serve-rejects-the-configuration).

## Before you retry

- **Read the recorded state first.** With an owner credential, `GET /agent-sandboxes/{operation_id}`
  returns the last recorded state and changes nothing. The `status` command makes a new
  observation instead, and it requests a stop if the execution authority has ended.
- **Keep the same idempotency key** when you retry a request whose outcome is unknown.
- **Use a new idempotency key** for each new `status` observation. An old key returns the old
  answer.
- **Treat unknown as possibly running.** A timeout, a 409 or an `uncertain` phase does not prove
  that the Sandbox stopped. Keep the output volume, and do not create a replacement or remove the
  Pod's scheduling gate by hand.

## Readiness checklist

Work through this list when `create` is refused or evidence stays unresolved. The full
requirements are in [Operator prerequisites](agent-sandbox.md#operator-prerequisites-not-installed-by-tessera).

1. `tessera serve` was started with both `--agent-sandbox-config` and `--agent-sandbox-sha256`.
   Without them, Sandbox execution is disabled.
2. The pinned upstream controller and the Sandbox resource definition are installed, and their
   identities match the approved target.
3. The approved strong runtime class exists. Plain `runc` is not accepted.
4. Default-deny ingress and egress policies, including DNS, are in place and enforced. No other
   policy that selects the Pod allows traffic.
5. The namespace belongs to this organization and project, and admission rules reject other
   writers.
6. All four witness reports are fresh. Each is accepted for five minutes after it completes.
7. The storage class, quota, cluster API token and CA references are available.
8. The kubeconfig reference is available and still matches its approved digest. Both are checked on
   every cluster request, and a mismatch appears only as unresolved evidence.

A missing backend looks different depending on the command:

| Command | What you see |
|---|---|
| `create` | 409 with `Sandbox prerequisites unavailable; create remains unclaimed.` |
| `run`, `status`, `stop` | A normal result with the phase `uncertain`, and exit status 1 |
| `release`, `collect`, `cleanup`, `egress-journal` | 409 with `sandbox_evidence_unresolved` |

These are the results when nothing else is wrong. Another refusal, such as a wrong epoch, can come
first, and `release` for an operation that was already released returns its recorded state.

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-RDY-001` | Never reported directly; a possible cause of SBX-RDY-002, SBX-RDY-003 and SBX-PHS-001 | This control service has no operator-configured Sandbox backend. | Restart tessera serve with both --agent-sandbox-config and --agent-sandbox-sha256. Without them agent Sandbox execution stays disabled. |
| `SBX-RDY-002` | API 409 | A create prerequisite could not be confirmed, so this attempt did not request a Sandbox; an earlier create for the same lease may have. Either control has no Sandbox backend, or a cluster, policy, runtime or witness check failed. | Read create_attempted and sandbox_uid in the recorded operation state before concluding that no Sandbox exists. Confirm that tessera serve was started with --agent-sandbox-config and --agent-sandbox-sha256, check the operator prerequisites and witness freshness, then repeat create with the same idempotency key. |
| `SBX-RDY-003` | API 409 | Control could not establish the Sandbox evidence this action needs. The specific reason is withheld: a missing backend, failed discovery, changed identity, policy drift and a stale witness all look the same here. | Confirm that control has a Sandbox backend, then inspect the retained operation state and the operator and cluster logs. Do not treat this as proof that the Sandbox stopped or is absent. |

## Configuration codes

The `deliver` command loads the operator configuration itself, so it can report these codes.

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-CFG-001` | CLI `deliver`; hidden cause of a `serve` refusal | The operator configuration or its authenticated witness evidence was rejected, and the cause was not identified. | Check the approved digest, the private file requirements, the token and the four witness reports, in that order. tessera serve --check-config tests the digest and schema without using the token or the witnesses. |
| `SBX-CFG-002` | CLI `deliver`; hidden cause of a `serve` refusal | Only one of the operator configuration and its approved digest was supplied. | Supply both: --agent-sandbox-config with --agent-sandbox-sha256 for serve, or --operator-config with --operator-sha256 for deliver. |
| `SBX-CFG-003` | CLI `deliver`; hidden cause of a `serve` refusal | The operator configuration file does not match its approved SHA-256 digest. | Review what changed in the file. Restore the approved version, or approve the new content and supply its lowercase SHA-256 digest. |
| `SBX-CFG-004` | CLI `deliver`; hidden cause of a `serve` refusal | The operator configuration file is missing or is not an acceptable private file. | Use an absolute path to a regular file, not a symbolic link, owned by the service user, with mode 0600, a single hard link and at most 128 KiB. |
| `SBX-CFG-005` | CLI `deliver`; hidden cause of a `serve` refusal | The operator configuration is not valid JSON of the expected shape. | Compare every field with the SandboxOperatorConfig description in the agent Sandbox guide. Unknown, missing and malformed fields are all refused. |
| `SBX-CFG-006` | CLI `deliver`; hidden cause of a `serve` refusal | The projected cluster API token is missing, empty, contains a line break or is not an acceptable private file. | Point token_reference at an absolute, regular, single-link file owned by the service user, with mode 0600 and at most 8 KiB, holding only the token and no trailing newline. |
| `SBX-CFG-007` | CLI `deliver`; hidden cause of a `serve` refusal | A witness report or witness authentication key is missing or is not an acceptable private file. | Make each report and key an absolute, regular, single-link file owned by the service user with mode 0600. Reports may be at most 2 MiB and keys at most 4 KiB. |
| `SBX-CFG-008` | CLI `deliver`; hidden cause of a `serve` refusal | A witness report does not match the digest recorded in the operator configuration. | If the report was refreshed, review it and update the recorded digests and the approved receipt. Otherwise restore the approved report. |
| `SBX-CFG-009` | CLI `deliver`; hidden cause of a `serve` refusal | A witness report could not be authenticated or read as a valid report. | Check that authentication_reference is the key of the witness service that sealed the report, then collect the report again. Do not edit a sealed report. |
| `SBX-CFG-010` | CLI `deliver`; hidden cause of a `serve` refusal | A witness report has expired or its times contradict each other. | Collect new reports: each is accepted for at most five minutes after it completes. If they are fresh, check the clocks of the control host and the witness services. |
| `SBX-CFG-011` | CLI `deliver`; hidden cause of a `serve` refusal | The witness evidence is for a different target, namespace, project, profile or witness identity. | Supply exactly the cni, quota, watchdog and admission witnesses, each outside the Sandbox namespace and measured for this exact target and network profile. Generic Job reports are not accepted. |
| `SBX-CFG-012` | CLI `deliver`; hidden cause of a `serve` refusal | A witness report lacks required native observations, or they do not show that the boundary is enforced. | Have the witness service measure every required case with a working control and a restricted subject. If a measurement shows no enforcement, fix the cluster rather than the report. |
| `SBX-CFG-013` | CLI `deliver`; hidden cause of a `serve` refusal | Two or more witnesses share an identity or an authentication key. | Give each of the four witness services its own identity and its own key. |
| `SBX-CFG-014` | CLI `deliver`; hidden cause of a `serve` refusal | The verified witness evidence does not match the receipt checksum approved in the target. | Review the current evidence. A new witness_sha256 changes the target, so it needs a new configuration digest and a new plan review. |
| `SBX-CFG-015` | CLI `deliver`; hidden cause of a `serve` refusal | The cluster client could not be built from the approved target and references. | Check that the server is an HTTPS origin with a literal IP address, and that the CA reference and its digest match the approved target. |

### When serve rejects the configuration

`tessera serve` checks the configuration before it accepts requests. If it is rejected, it prints:

```text
serve configuration error: Sandbox operator configuration or authenticated witness rejected
```

To narrow down the cause, run the same `serve` command with `--check-config` added. This checks
that both options are present, that the configuration file is private, and that its digest and
fields are correct. It does not read the token or the witness reports.

- If the check prints the same error, look at `SBX-CFG-002` to `SBX-CFG-005`.
- If the check passes, look at `SBX-CFG-006` to `SBX-CFG-015`. Expired witness reports
  (`SBX-CFG-010`) are worth checking first.

## Credential and request codes

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-AUTH-001` | API 401; CLI, HTTP 401 | Control did not accept the credential. It may be unknown, expired, revoked or of the wrong kind for this command. | Use a current worker credential for create, run, release, egress-journal and deliver, and a current owner credential for status, stop, collect and cleanup. |
| `SBX-AUTH-002` | API 403 | This action needs an owner credential, but another kind was used. | Repeat status, stop, collect or cleanup with the owner's or an enrolled person's credential file. |
| `SBX-AUTH-003` | API 403 | The worker is retired, or is not assigned or authorized for this work. | Use the worker named in the execution grant. If it is retired, stop the operation and issue a new grant to a ready worker. |
| `SBX-REQ-001` | API 422; CLI, HTTP 422 | The request body was invalid. | Check that the epoch is a positive integer. For cleanup, also check the manifest ID and its 64-character lowercase SHA-256 digest. |
| `SBX-REQ-002` | API 400 | The idempotency key is missing, blank or too long. | Send an idempotency key of 1 to 128 characters. |
| `SBX-REQ-003` | API 409 | This idempotency key was already used for a different request. | To retry the earlier request, repeat it exactly. For a new request, choose a new key. |

## Refusal codes

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-REF-001` | API 404 | The Sandbox operation or its project is not visible to this credential. | Check the operation ID returned by create, and that the credential belongs to the same organization and project. |
| `SBX-REF-002` | API 404 | The operation exists but no Sandbox was ever bound to it. | Check that the operation uses the agent-sandbox profile. If it does, complete create for its lease first. |
| `SBX-REF-003` | API 403 | This operation belongs to a different worker. | Use the credential of the worker that created the operation. |
| `SBX-REF-004` | API 403 | The caller is not the assigned worker, or the epoch is not the operation's epoch. | Use the assigned worker's credential and the epoch of the lease that created the operation. |
| `SBX-REF-005` | API 403 | Only the assigned worker may record the egress journal. | Run egress-journal with the assigned worker's credential. |
| `SBX-REF-006` | API 409 | Execution was cancelled or fenced, so it cannot start or continue. | Do not retry create, run or release. Confirm that the Sandbox stopped, collect any outputs, and use a new grant for new work. |
| `SBX-REF-007` | API 409 | The approved package changed after this operation was created. | Stop this operation. Start new work from the current approved plan and a new grant. |
| `SBX-REF-008` | API 409 | Recorded Sandbox identities contradict each other, so control refused to act. | Do not retry, and do not edit the stored state. Keep the operation and its cluster objects, and have an operator compare the recorded identities with the cluster. |
| `SBX-REF-009` | API 409 | Release needs a running Sandbox with exactly one Pod that is still gated. | Complete run, wait for the controller to create the gated Pod, then release. If there is more than one Pod, stop and investigate. |
| `SBX-REF-010` | API 409 | The Pod was replaced. Release authority covers only the original Pod. | Do not remove the gate by hand. Stop this operation and start new work with a new grant. |
| `SBX-REF-011` | API 409 | The requested Sandbox action is not supported. | Use one of the documented lifecycle commands, and check that the client and control versions match. |
| `SBX-REF-012` | API 409 | The cleanup manifest is unknown, or does not match the outputs that were uploaded. | Use the manifest ID and digest produced by deliver for this operation. If delivery did not finish, finish it before cleanup. |
| `SBX-REF-013` | API 409 | The operation has no egress proxy, so there is no egress journal to record. | Skip egress-journal for this operation. It applies only to the allowlist egress profile. |
| `SBX-REF-014` | API 409 | The epoch does not match the one frozen for this operation. | Repeat the command with the epoch of the lease that created the operation. |
| `SBX-REF-015` | API 409 | There is no fresh proof that the Sandbox has stopped. | Run stop, then run status with a new idempotency key until it reports the quiescent phase, and try again. Keep the output volume until then. |
| `SBX-REF-016` | API 409 | The egress proxy journal could not be read, or the Sandbox evidence around it could not be confirmed. Nothing was recorded. | Keep the proxy Pod, because deleting it loses the journal. Check that the Pod and its log are still available, and that the Sandbox, its volume and its Pods still match the recorded identities, then retry. |
| `SBX-REF-017` | API 409 | The egress proxy journal is too large to record. | Keep the proxy Pod and have an operator review its log. Retrying does not make the journal smaller, and cleanup stays blocked. |
| `SBX-REF-018` | API 409 | The operation's egress policy is not the approved one. | Do not reuse this operation. Review the approved plan, and start new work with a new grant. |
| `SBX-REF-019` | API 409 | The plan declares no output files, so there is nothing to collect. | Skip collect. If outputs were expected, declare them in a new plan. |
| `SBX-REF-020` | API 409 | Cleanup was requested before execution was stopped. | Run stop, confirm the quiescent phase with status, then run cleanup. |
| `SBX-REF-021` | API 409 | Cleanup would delete the egress proxy before its journal was recorded. | Run egress-journal with the worker credential, then run cleanup. |
| `SBX-REF-022` | API 409 | Cleanup was already started once, and its result must be checked by hand. | Compare the recorded object UIDs with the cluster. Do not delete an object that has the same name but a different UID. |
| `SBX-REF-023` | API 409 | The execution lease or grant has expired, was fenced or is no longer active. | Check the epoch. If the authority has ended, stop any existing operation and ask the owner for a new grant. |
| `SBX-REF-024` | API 409 | The approved plan cannot run as an agent Sandbox on this target. | Check that the plan uses the agent-sandbox profile, targets this organization and project, stays within the profile limits and, for egress, pins a proxy image. Then have the revised plan approved. |
| `SBX-REF-025` | API 404 | The execution lease was not found. | Check the lease ID, and that the credential belongs to the worker holding the lease. |
| `SBX-REF-026` | API 403 | Control was restored from a backup and refuses all changes until recovery is complete. | Follow the recovery guide before sending any more commands. |
| `SBX-REF-027` | API 409 | This operation dates from before a restore and awaits independent recovery. | Do not start a replacement until the original execution has been reconciled as the recovery guide describes. |
| `SBX-REF-028` | API 409 | The egress journal of this operation is already recorded. The earlier record is unchanged. | Do not record it again. Continue with the remaining steps, such as deliver and cleanup. |
| `SBX-REF-029` | API 409 | The egress proxy allowed a connection to a destination outside the approved allowlist. The journal was not recorded. | Treat this as a policy violation and do not retry. Stop the operation if it is still running, keep the proxy Pod and its log, and escalate to the operator responsible for security. |

For `SBX-REF-026` and `SBX-REF-027`, see [the recovery guide](recovery.md).

## Command-line codes

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-CLI-001` | CLI, before or outside a control request | The credential file is missing, is not private or does not hold a single token. | Use a regular file, not a symbolic link, owned by the user running the command, with mode 0600, a single hard link and one ASCII token of at most 4 KiB. |
| `SBX-CLI-002` | CLI, before or outside a control request | The control URL is not acceptable. | Give only the scheme, host and optional port, without a path or credentials. Use HTTPS; plain HTTP is accepted only for a literal loopback address. |
| `SBX-CLI-003` | CLI, before or outside a control request | An identifier or idempotency key contains characters that cannot be sent. | Copy the lease or operation ID exactly, and use a short idempotency key of plain ASCII characters. |
| `SBX-CLI-004` | CLI, before or outside a control request | A local file that the command needs is missing or is not an acceptable private file. | For deliver, check the package file: an absolute path to a regular, single-link file owned by the user running the command, with mode 0600 and at most 1 MiB. |
| `SBX-CLI-005` | CLI, before or outside a control request | The package file is not valid JSON or does not match this delivery, or no collector image is approved. | Use the frozen package of this exact operation, epoch and target, and set a digest-pinned collector_image in the operator configuration. |
| `SBX-CLI-006` | CLI, before or outside a control request | The custody directory is missing or is not private. | Create the directory before running deliver. It must be owned by the user running the command, have mode 0700 and not be a symbolic link. |
| `SBX-CLI-007` | CLI, anything not listed | Evidence needed to collect the outputs could not be confirmed. | Keep the output volume, the collector Pod and the custody directory. Confirm that the Sandbox is quiescent, check the operator and cluster logs, then retry deliver. |
| `SBX-CLI-008` | CLI, control connection | The connection to control failed. If it broke after the request was sent, control may still have acted on it. | Check that control is running and that its address and TLS certificate are correct. Read the recorded operation state, then retry with the same idempotency key. |
| `SBX-CLI-009` | CLI, control connection | Control did not answer in time, so the outcome is unknown. | Do not assume that the command failed. Read the recorded operation state, then retry with the same idempotency key. |
| `SBX-CLI-010` | CLI, control connection | The server answered with a redirect, which is never followed because the request carries a credential. | Set the control URL to the final control address instead of one that redirects. |
| `SBX-CLI-011` | CLI, control connection | The answer was not a usable control response. | Check that the control URL reaches Tessera control and not a proxy or login page. The command may have taken effect, so read the recorded operation state before retrying. |
| `SBX-CLI-012` | CLI, control connection | An earlier request from this command is still in progress. | Wait for it to finish, read the recorded operation state, then retry with the same idempotency key. |
| `SBX-CLI-013` | CLI, HTTP 403 | Control recognised the credential but refused the action. | Check that the command uses the right kind of credential, the assigned worker and the exact epoch, and that control is not held after a restore. |
| `SBX-CLI-014` | CLI, HTTP 404 | Control did not find the lease, operation or Sandbox binding. | Check the ID, that the credential belongs to the same organization and project, and that the control URL is the right one. |
| `SBX-CLI-015` | CLI, HTTP 409 | Control refused the command because of the current state or missing evidence. The command line does not receive the detailed reason. | Confirm that control has a Sandbox backend, read the recorded operation state and compare it with the 409 refusals in the troubleshooting guide. Keep the same idempotency key if you retry. |
| `SBX-CLI-016` | CLI, HTTP 408/425/429/500/502/503/504 | Control was busy or failed while handling the command, so the outcome may be unknown. | Check the control service and its logs. Read the recorded operation state, then retry with the same idempotency key. |
| `SBX-CLI-017` | CLI, HTTP 400 | Control rejected the form of the request. The command line does not receive the detailed reason. | Check that the idempotency key has 1 to 128 characters and that the lease or operation ID was copied exactly. The deliver command makes its own keys, so for deliver check the control logs instead. |

## Result phase codes

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-PHS-001` | CLI, result phase `uncertain` | The command was recorded, but its effect or the Sandbox state could not be confirmed. The workload may be running. | Confirm that control has a Sandbox backend and can reach the cluster, then run status with a new idempotency key. Do not create a replacement or delete the output volume. |
| `SBX-PHS-002` | CLI, result phase `cleanup_uncertain` | Cleanup started, but deletion could not be confirmed. Some objects may remain. | Compare the recorded object UIDs with the cluster and reconcile them by hand. Do not delete an object that has the same name but a different UID. |

If nothing in the catalog matches, the command prints the general entry:

| Code | Where you see it | Meaning | Next step |
|---|---|---|---|
| `SBX-GEN-001` | CLI, anything not listed | The failure does not match a known Sandbox fault, so its cause is not shown. | Read the last recorded operation state before retrying, and check the operator, control and cluster logs for the same time. |

## API error bodies

The API does not return guidance codes. Its bodies have a `detail` field, and `SBX-AUTH-002` can
also come with a `code` field. Match the status and the exact `detail` text here:

| Status | `detail` | Code |
|---|---|---|
| 400 | `A valid Idempotency-Key is required.` | `SBX-REQ-002` |
| 401 | `Unauthorized` | `SBX-AUTH-001` |
| 403 | `This route is for the owner: only the root owner credential or an enrolled person's session may use it.` | `SBX-AUTH-002` |
| 403 | `A human is required for execution authority.` | `SBX-AUTH-002` |
| 403 | `Worker is not assigned to this execution grant.` | `SBX-AUTH-003` |
| 403 | `Worker is not authorized for this project.` | `SBX-AUTH-003` |
| 403 | `Worker is retired.` | `SBX-AUTH-003` |
| 403 | `Worker does not own this Sandbox operation.` | `SBX-REF-003` |
| 403 | `Current assigned worker and exact operation epoch required.` | `SBX-REF-004` |
| 403 | `Only the assigned worker may record a Sandbox egress journal.` | `SBX-REF-005` |
| 403 | `Control state is held after restore; mutations are disabled.` | `SBX-REF-026` |
| 404 | `Sandbox operation was not found.` | `SBX-REF-001` |
| 404 | `Project was not found.` | `SBX-REF-001` |
| 404 | `Sandbox binding was not found.` | `SBX-REF-002` |
| 404 | `Execution lease was not found.` | `SBX-REF-025` |
| 409 | `Sandbox prerequisites unavailable; create remains unclaimed.` | `SBX-RDY-002` |
| 409 | `sandbox_evidence_unresolved` | `SBX-RDY-003` |
| 409 | `Idempotency key was already used with a different request.` | `SBX-REQ-003` |
| 409 | `Sandbox execution is cancelled or fenced.` | `SBX-REF-006` |
| 409 | `Sandbox package is no longer current.` | `SBX-REF-007` |
| 409 | `Immutable Sandbox binding has inconsistent egress markers.` | `SBX-REF-008` |
| 409 | `Immutable Sandbox binding conflicts with operation identity.` | `SBX-REF-008` |
| 409 | `Sandbox provider UID conflicts with durable operation identity.` | `SBX-REF-008` |
| 409 | `Exactly one gated Pod must exist before release.` | `SBX-REF-009` |
| 409 | `Replacement Pod cannot consume original release authority.` | `SBX-REF-010` |
| 409 | `Unsupported Sandbox action.` | `SBX-REF-011` |
| 409 | `Exact durable upload manifest required for cleanup.` | `SBX-REF-012` |
| 409 | `Manifest checksum or frozen output identity conflicts.` | `SBX-REF-012` |
| 409 | `Manifest does not match durable uploaded artifacts.` | `SBX-REF-012` |
| 409 | `Sandbox binding does not use the egress profile.` | `SBX-REF-013` |
| 409 | `Egress journal epoch is no longer current.` | `SBX-REF-014` |
| 409 | `Collection epoch does not match the frozen operation.` | `SBX-REF-014` |
| 409 | `Fresh terminal/suspended Sandbox evidence required first.` | `SBX-REF-015` |
| 409 | `Fresh stopped-Pod evidence required for a collection handoff.` | `SBX-REF-015` |
| 409 | `Unknown or active Pods prevent collection/deletion.` | `SBX-REF-015` |
| 409 | `Proxy journal unavailable; nothing was recorded.` | `SBX-REF-016` |
| 409 | `Proxy journal summary exceeds the recordable bound.` | `SBX-REF-017` |
| 409 | `Operation package does not match the approved egress policy.` | `SBX-REF-018` |
| 409 | `Operation declares no outputs to collect.` | `SBX-REF-019` |
| 409 | `Cleanup requires separately stopped execution.` | `SBX-REF-020` |
| 409 | `Record the egress journal before deleting the proxy Pod.` | `SBX-REF-021` |
| 409 | `Cleanup already claimed; explicit UID reconciliation required.` | `SBX-REF-022` |
| 409 | `Execution lease is no longer current.` | `SBX-REF-023` |
| 409 | `Execution lease expired while preparing its package.` | `SBX-REF-023` |
| 409 | `Execution grant epoch is fenced.` | `SBX-REF-023` |
| 409 | `Execution grant is not active for lease authority.` | `SBX-REF-023` |
| 409 | `Execution grant has expired and remains unreconciled.` | `SBX-REF-023` |
| 409 | `Requested execution adapter does not match the admitted task profile.` | `SBX-REF-024` |
| 409 | `Sandbox namespace target is not bound to this tenant/project.` | `SBX-REF-024` |
| 409 | `Sandbox workload exceeds the fixed profile bounds.` | `SBX-REF-024` |
| 409 | `Sandbox target does not pin an egress proxy image (ADR 0034).` | `SBX-REF-024` |
| 409 | `Original worker identity is fenced pending independent recovery.` | `SBX-REF-027` |
| 409 | `An egress journal was already recorded for this operation.` | `SBX-REF-028` |
| 409 | `Egress journal allowed a destination outside the frozen allowlist.` | `SBX-REF-029` |
| 422 | `Invalid request.` | `SBX-REQ-001` |

Other parts of control can refuse a request with a `detail` that is not listed. Read that text as it
is. Examples are:

- checks of the worker, execution grant, approved plan, project limits, and snapshot and skill
  releases, during `create`, `run` and `release`;
- checks of the approved plan and the journal totals during `egress-journal`;
- artifact storage checks during `cleanup`.

## Related pages

- [Agent Sandbox guide](agent-sandbox.md)
- [Sandbox egress](sandbox-egress.md)
- [Runtime witnesses](runtime-witnesses.md)
- [Recovery](recovery.md)
- [Decision 0030: direct agent Sandbox](decisions/0030-direct-agent-sandbox.md)
