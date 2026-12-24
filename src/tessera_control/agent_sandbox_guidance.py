"""Fixed operator guidance for agent Sandbox readiness, configuration and refusals.

Pure classification only: no I/O and no network. Untrusted text is compared with known
messages and never returned, so callers print catalog text and nothing else. The catalog is
documented in docs/agent-sandbox-troubleshooting.md, which tests keep in step with it.
"""

import errno
import json
from dataclasses import dataclass

GUIDANCE_SCHEMA = "tessera.agent-sandbox.guidance.v1"


@dataclass(frozen=True)
class Entry:
    """One fault. The match fields say where it is recognised; empty ones never match.

    ``statuses`` with ``details`` match an API body exactly; ``statuses`` alone match any
    detail. ``http`` and ``reasons`` match a CLI control-channel failure, whose response
    detail is not kept. ``messages`` match a local exception, ``config`` the private cause of
    a rejected operator configuration, and ``phases`` a result phase.
    """

    code: str
    meaning: str
    next_step: str
    statuses: tuple[int, ...] = ()
    details: tuple[str, ...] = ()
    http: tuple[int, ...] = ()
    reasons: tuple[str, ...] = ()
    messages: tuple[str, ...] = ()
    config: tuple[str, ...] = ()
    phases: tuple[str, ...] = ()
    seen_as: str = ""

    @property
    def where(self) -> str:
        """Where an operator meets this entry, for the documentation page."""
        if self.seen_as:
            return self.seen_as
        seen = []
        if self.statuses:
            seen.append("API " + "/".join(map(str, self.statuses)))
        if self.http:
            seen.append("CLI, HTTP " + "/".join(map(str, self.http)))
        if self.reasons:
            seen.append("CLI, control connection")
        if self.phases:
            seen.append("CLI, result phase " + "/".join(f"`{phase}`" for phase in self.phases))
        if self.config:
            seen.append("CLI `deliver`; hidden cause of a `serve` refusal")
        elif self.messages:
            seen.append("CLI, before or outside a control request")
        return "; ".join(seen) or "CLI, anything not listed"


REJECTED_CONFIGURATION = "Sandbox operator configuration or authenticated witness rejected"
EVIDENCE_UNRESOLVED = "sandbox_evidence_unresolved"

FALLBACK = Entry(
    "SBX-GEN-001",
    "The failure does not match a known Sandbox fault, so its cause is not shown.",
    "Read the last recorded operation state before retrying, and check the operator, control "
    "and cluster logs for the same time.",
)

CATALOG = (
    # Readiness
    Entry(
        "SBX-RDY-001",
        "This control service has no operator-configured Sandbox backend.",
        "Restart tessera serve with both --agent-sandbox-config and --agent-sandbox-sha256. "
        "Without them agent Sandbox execution stays disabled.",
        seen_as="Never reported directly; a possible cause of SBX-RDY-002, SBX-RDY-003 and "
        "SBX-PHS-001",
    ),
    Entry(
        "SBX-RDY-002",
        "A create prerequisite could not be confirmed, so this attempt did not request a Sandbox; "
        "an earlier create for the same lease may have. Either control has no Sandbox backend, or "
        "a cluster, policy, runtime or witness check failed.",
        "Read create_attempted and sandbox_uid in the recorded operation state before concluding "
        "that no Sandbox exists. Confirm that tessera serve was started with "
        "--agent-sandbox-config and --agent-sandbox-sha256, check the operator prerequisites and "
        "witness freshness, then repeat create with the same idempotency key.",
        statuses=(409,),
        details=("Sandbox prerequisites unavailable; create remains unclaimed.",),
    ),
    Entry(
        "SBX-RDY-003",
        "Control could not establish the Sandbox evidence this action needs. The specific reason "
        "is withheld: a missing backend, failed discovery, changed identity, policy drift and a "
        "stale witness all look the same here.",
        "Confirm that control has a Sandbox backend, then inspect the retained operation state "
        "and the operator and cluster logs. Do not treat this as proof that the Sandbox stopped "
        "or is absent.",
        statuses=(409,),
        details=(EVIDENCE_UNRESOLVED,),
    ),
    # Operator configuration
    Entry(
        "SBX-CFG-001",
        "The operator configuration or its authenticated witness evidence was rejected, and the "
        "cause was not identified.",
        "Check the approved digest, the private file requirements, the token and the four "
        "witness reports, in that order. tessera serve --check-config tests the digest and "
        "schema without using the token or the witnesses.",
        config=(REJECTED_CONFIGURATION,),
    ),
    Entry(
        "SBX-CFG-002",
        "Only one of the operator configuration and its approved digest was supplied.",
        "Supply both: --agent-sandbox-config with --agent-sandbox-sha256 for serve, or "
        "--operator-config with --operator-sha256 for deliver.",
        config=("config and its approval digest are both required",),
    ),
    Entry(
        "SBX-CFG-003",
        "The operator configuration file does not match its approved SHA-256 digest.",
        "Review what changed in the file. Restore the approved version, or approve the new "
        "content and supply its lowercase SHA-256 digest.",
        config=("operator config digest mismatch",),
    ),
    Entry(
        "SBX-CFG-004",
        "The operator configuration file is missing or is not an acceptable private file.",
        "Use an absolute path to a regular file, not a symbolic link, owned by the service user, "
        "with mode 0600, a single hard link and at most 128 KiB.",
        config=("stage:config",),
    ),
    Entry(
        "SBX-CFG-005",
        "The operator configuration is not valid JSON of the expected shape.",
        "Compare every field with the SandboxOperatorConfig description in the agent Sandbox "
        "guide. Unknown, missing and malformed fields are all refused.",
        config=("stage:schema",),
    ),
    Entry(
        "SBX-CFG-006",
        "The projected cluster API token is missing, empty, contains a line break or is not an "
        "acceptable private file.",
        "Point token_reference at an absolute, regular, single-link file owned by the service "
        "user, with mode 0600 and at most 8 KiB, holding only the token and no trailing newline.",
        config=("projected token reference unavailable", "stage:token"),
    ),
    Entry(
        "SBX-CFG-007",
        "A witness report or witness authentication key is missing or is not an acceptable "
        "private file.",
        "Make each report and key an absolute, regular, single-link file owned by the service "
        "user with mode 0600. Reports may be at most 2 MiB and keys at most 4 KiB.",
        config=("stage:witness-file",),
    ),
    Entry(
        "SBX-CFG-008",
        "A witness report does not match the digest recorded in the operator configuration.",
        "If the report was refreshed, review it and update the recorded digests and the approved "
        "receipt. Otherwise restore the approved report.",
        config=("witness reference digest changed",),
    ),
    Entry(
        "SBX-CFG-009",
        "A witness report could not be authenticated or read as a valid report.",
        "Check that authentication_reference is the key of the witness service that sealed the "
        "report, then collect the report again. Do not edit a sealed report.",
        config=("stage:witness",),
    ),
    Entry(
        "SBX-CFG-010",
        "A witness report has expired or its times contradict each other.",
        "Collect new reports: each is accepted for at most five minutes after it completes. If "
        "they are fresh, check the clocks of the control host and the witness services.",
        config=("independent witness expired or contradictory",),
    ),
    Entry(
        "SBX-CFG-011",
        "The witness evidence is for a different target, namespace, project, profile or witness "
        "identity.",
        "Supply exactly the cni, quota, watchdog and admission witnesses, each outside the "
        "Sandbox namespace and measured for this exact target and network profile. Generic Job "
        "reports are not accepted.",
        config=(
            "witness target/kinds mismatch",
            "independent witness authority mismatch",
            "generic report does not cover direct Sandbox scope",
        ),
    ),
    Entry(
        "SBX-CFG-012",
        "A witness report lacks required native observations, or they do not show that the "
        "boundary is enforced.",
        "Have the witness service measure every required case with a working control and a "
        "restricted subject. If a measurement shows no enforcement, fix the cluster rather than "
        "the report.",
        config=(
            "complete native Sandbox observations required",
            "native control/restricted observations missing",
            "native request/response custody required",
            "native observation attribution mismatch",
            "native observations do not establish the required boundary",
        ),
    ),
    Entry(
        "SBX-CFG-013",
        "Two or more witnesses share an identity or an authentication key.",
        "Give each of the four witness services its own identity and its own key.",
        config=("independent witness identities/keys must be distinct",),
    ),
    Entry(
        "SBX-CFG-014",
        "The verified witness evidence does not match the receipt checksum approved in the target.",
        "Review the current evidence. A new witness_sha256 changes the target, so it needs a new "
        "configuration digest and a new plan review.",
        config=("approved witness receipt checksum mismatch",),
    ),
    Entry(
        "SBX-CFG-015",
        "The cluster client could not be built from the approved target and references.",
        "Check that the server is an HTTPS origin with a literal IP address, and that the CA "
        "reference and its digest match the approved target.",
        config=("stage:client",),
    ),
    # Authentication and request form
    Entry(
        "SBX-AUTH-001",
        "Control did not accept the credential. It may be unknown, expired, revoked or of the "
        "wrong kind for this command.",
        "Use a current worker credential for create, run, release, egress-journal and deliver, "
        "and a current owner credential for status, stop, collect and cleanup.",
        statuses=(401,),
        http=(401,),
    ),
    Entry(
        "SBX-AUTH-002",
        "This action needs an owner credential, but another kind was used.",
        "Repeat status, stop, collect or cleanup with the owner's or an enrolled person's "
        "credential file.",
        statuses=(403,),
        details=(
            "This route is for the owner: only the root owner credential or an enrolled "
            "person's session may use it.",
            "A human is required for execution authority.",
        ),
    ),
    Entry(
        "SBX-AUTH-003",
        "The worker is retired, or is not assigned or authorized for this work.",
        "Use the worker named in the execution grant. If it is retired, stop the operation and "
        "issue a new grant to a ready worker.",
        statuses=(403,),
        details=(
            "Worker is not assigned to this execution grant.",
            "Worker is not authorized for this project.",
            "Worker is retired.",
        ),
    ),
    Entry(
        "SBX-REQ-001",
        "The request body was invalid.",
        "Check that the epoch is a positive integer. For cleanup, also check the manifest ID and "
        "its 64-character lowercase SHA-256 digest.",
        statuses=(422,),
        http=(422,),
    ),
    Entry(
        "SBX-REQ-002",
        "The idempotency key is missing, blank or too long.",
        "Send an idempotency key of 1 to 128 characters.",
        statuses=(400,),
        details=("A valid Idempotency-Key is required.",),
    ),
    Entry(
        "SBX-REQ-003",
        "This idempotency key was already used for a different request.",
        "To retry the earlier request, repeat it exactly. For a new request, choose a new key.",
        statuses=(409,),
        details=("Idempotency key was already used with a different request.",),
    ),
    # Refusals
    Entry(
        "SBX-REF-001",
        "The Sandbox operation or its project is not visible to this credential.",
        "Check the operation ID returned by create, and that the credential belongs to the same "
        "organization and project.",
        statuses=(404,),
        details=("Sandbox operation was not found.", "Project was not found."),
    ),
    Entry(
        "SBX-REF-002",
        "The operation exists but no Sandbox was ever bound to it.",
        "Check that the operation uses the agent-sandbox profile. If it does, complete create "
        "for its lease first.",
        statuses=(404,),
        details=("Sandbox binding was not found.",),
    ),
    Entry(
        "SBX-REF-003",
        "This operation belongs to a different worker.",
        "Use the credential of the worker that created the operation.",
        statuses=(403,),
        details=("Worker does not own this Sandbox operation.",),
    ),
    Entry(
        "SBX-REF-004",
        "The caller is not the assigned worker, or the epoch is not the operation's epoch.",
        "Use the assigned worker's credential and the epoch of the lease that created the "
        "operation.",
        statuses=(403,),
        details=("Current assigned worker and exact operation epoch required.",),
    ),
    Entry(
        "SBX-REF-005",
        "Only the assigned worker may record the egress journal.",
        "Run egress-journal with the assigned worker's credential.",
        statuses=(403,),
        details=("Only the assigned worker may record a Sandbox egress journal.",),
    ),
    Entry(
        "SBX-REF-006",
        "Execution was cancelled or fenced, so it cannot start or continue.",
        "Do not retry create, run or release. Confirm that the Sandbox stopped, collect any "
        "outputs, and use a new grant for new work.",
        statuses=(409,),
        details=("Sandbox execution is cancelled or fenced.",),
    ),
    Entry(
        "SBX-REF-007",
        "The approved package changed after this operation was created.",
        "Stop this operation. Start new work from the current approved plan and a new grant.",
        statuses=(409,),
        details=("Sandbox package is no longer current.",),
    ),
    Entry(
        "SBX-REF-008",
        "Recorded Sandbox identities contradict each other, so control refused to act.",
        "Do not retry, and do not edit the stored state. Keep the operation and its cluster "
        "objects, and have an operator compare the recorded identities with the cluster.",
        statuses=(409,),
        details=(
            "Immutable Sandbox binding has inconsistent egress markers.",
            "Immutable Sandbox binding conflicts with operation identity.",
            "Sandbox provider UID conflicts with durable operation identity.",
        ),
    ),
    Entry(
        "SBX-REF-009",
        "Release needs a running Sandbox with exactly one Pod that is still gated.",
        "Complete run, wait for the controller to create the gated Pod, then release. If there "
        "is more than one Pod, stop and investigate.",
        statuses=(409,),
        details=("Exactly one gated Pod must exist before release.",),
    ),
    Entry(
        "SBX-REF-010",
        "The Pod was replaced. Release authority covers only the original Pod.",
        "Do not remove the gate by hand. Stop this operation and start new work with a new grant.",
        statuses=(409,),
        details=("Replacement Pod cannot consume original release authority.",),
    ),
    Entry(
        "SBX-REF-011",
        "The requested Sandbox action is not supported.",
        "Use one of the documented lifecycle commands, and check that the client and control "
        "versions match.",
        statuses=(409,),
        details=("Unsupported Sandbox action.",),
    ),
    Entry(
        "SBX-REF-012",
        "The cleanup manifest is unknown, or does not match the outputs that were uploaded.",
        "Use the manifest ID and digest produced by deliver for this operation. If delivery did "
        "not finish, finish it before cleanup.",
        statuses=(409,),
        details=(
            "Exact durable upload manifest required for cleanup.",
            "Manifest checksum or frozen output identity conflicts.",
            "Manifest does not match durable uploaded artifacts.",
        ),
    ),
    Entry(
        "SBX-REF-013",
        "The operation has no egress proxy, so there is no egress journal to record.",
        "Skip egress-journal for this operation. It applies only to the allowlist egress profile.",
        statuses=(409,),
        details=("Sandbox binding does not use the egress profile.",),
    ),
    Entry(
        "SBX-REF-014",
        "The epoch does not match the one frozen for this operation.",
        "Repeat the command with the epoch of the lease that created the operation.",
        statuses=(409,),
        details=(
            "Egress journal epoch is no longer current.",
            "Collection epoch does not match the frozen operation.",
        ),
    ),
    Entry(
        "SBX-REF-015",
        "There is no fresh proof that the Sandbox has stopped.",
        "Run stop, then run status with a new idempotency key until it reports the quiescent "
        "phase, and try again. Keep the output volume until then.",
        statuses=(409,),
        details=(
            "Fresh terminal/suspended Sandbox evidence required first.",
            "Fresh stopped-Pod evidence required for a collection handoff.",
            "Unknown or active Pods prevent collection/deletion.",
        ),
    ),
    Entry(
        "SBX-REF-016",
        "The egress proxy journal could not be read, or the Sandbox evidence around it could not "
        "be confirmed. Nothing was recorded.",
        "Keep the proxy Pod, because deleting it loses the journal. Check that the Pod and its "
        "log are still available, and that the Sandbox, its volume and its Pods still match the "
        "recorded identities, then retry.",
        statuses=(409,),
        details=("Proxy journal unavailable; nothing was recorded.",),
    ),
    Entry(
        "SBX-REF-017",
        "The egress proxy journal is too large to record.",
        "Keep the proxy Pod and have an operator review its log. Retrying does not make the "
        "journal smaller, and cleanup stays blocked.",
        statuses=(409,),
        details=("Proxy journal summary exceeds the recordable bound.",),
    ),
    Entry(
        "SBX-REF-018",
        "The operation's egress policy is not the approved one.",
        "Do not reuse this operation. Review the approved plan, and start new work with a new "
        "grant.",
        statuses=(409,),
        details=("Operation package does not match the approved egress policy.",),
    ),
    Entry(
        "SBX-REF-019",
        "The plan declares no output files, so there is nothing to collect.",
        "Skip collect. If outputs were expected, declare them in a new plan.",
        statuses=(409,),
        details=("Operation declares no outputs to collect.",),
    ),
    Entry(
        "SBX-REF-020",
        "Cleanup was requested before execution was stopped.",
        "Run stop, confirm the quiescent phase with status, then run cleanup.",
        statuses=(409,),
        details=("Cleanup requires separately stopped execution.",),
    ),
    Entry(
        "SBX-REF-021",
        "Cleanup would delete the egress proxy before its journal was recorded.",
        "Run egress-journal with the worker credential, then run cleanup.",
        statuses=(409,),
        details=("Record the egress journal before deleting the proxy Pod.",),
    ),
    Entry(
        "SBX-REF-022",
        "Cleanup was already started once, and its result must be checked by hand.",
        "Compare the recorded object UIDs with the cluster. Do not delete an object that has the "
        "same name but a different UID.",
        statuses=(409,),
        details=("Cleanup already claimed; explicit UID reconciliation required.",),
    ),
    Entry(
        "SBX-REF-023",
        "The execution lease or grant has expired, was fenced or is no longer active.",
        "Check the epoch. If the authority has ended, stop any existing operation and ask the "
        "owner for a new grant.",
        statuses=(409,),
        details=(
            "Execution lease is no longer current.",
            "Execution lease expired while preparing its package.",
            "Execution grant epoch is fenced.",
            "Execution grant is not active for lease authority.",
            "Execution grant has expired and remains unreconciled.",
        ),
    ),
    Entry(
        "SBX-REF-024",
        "The approved plan cannot run as an agent Sandbox on this target.",
        "Check that the plan uses the agent-sandbox profile, targets this organization and "
        "project, stays within the profile limits and, for egress, pins a proxy image. Then have "
        "the revised plan approved.",
        statuses=(409,),
        details=(
            "Requested execution adapter does not match the admitted task profile.",
            "Sandbox namespace target is not bound to this tenant/project.",
            "Sandbox workload exceeds the fixed profile bounds.",
            "Sandbox target does not pin an egress proxy image (ADR 0034).",
        ),
    ),
    Entry(
        "SBX-REF-025",
        "The execution lease was not found.",
        "Check the lease ID, and that the credential belongs to the worker holding the lease.",
        statuses=(404,),
        details=("Execution lease was not found.",),
    ),
    Entry(
        "SBX-REF-026",
        "Control was restored from a backup and refuses all changes until recovery is complete.",
        "Follow the recovery guide before sending any more commands.",
        statuses=(403,),
        details=("Control state is held after restore; mutations are disabled.",),
    ),
    Entry(
        "SBX-REF-027",
        "This operation dates from before a restore and awaits independent recovery.",
        "Do not start a replacement until the original execution has been reconciled as the "
        "recovery guide describes.",
        statuses=(409,),
        details=("Original worker identity is fenced pending independent recovery.",),
    ),
    Entry(
        "SBX-REF-028",
        "The egress journal of this operation is already recorded. The earlier record is "
        "unchanged.",
        "Do not record it again. Continue with the remaining steps, such as deliver and cleanup.",
        statuses=(409,),
        details=("An egress journal was already recorded for this operation.",),
    ),
    Entry(
        "SBX-REF-029",
        "The egress proxy allowed a connection to a destination outside the approved allowlist. "
        "The journal was not recorded.",
        "Treat this as a policy violation and do not retry. Stop the operation if it is still "
        "running, keep the proxy Pod and its log, and escalate to the operator responsible for "
        "security.",
        statuses=(409,),
        details=("Egress journal allowed a destination outside the frozen allowlist.",),
    ),
    # CLI
    Entry(
        "SBX-CLI-001",
        "The credential file is missing, is not private or does not hold a single token.",
        "Use a regular file, not a symbolic link, owned by the user running the command, with "
        "mode 0600, a single hard link and one ASCII token of at most 4 KiB.",
        messages=(
            "Worker credential file is unavailable or not private.",
            "Worker credential file exceeds its bound.",
            "Worker credential file is invalid.",
            "Bearer token must be a bounded header value.",
            "Bearer token must be ASCII.",
        ),
    ),
    Entry(
        "SBX-CLI-002",
        "The control URL is not acceptable.",
        "Give only the scheme, host and optional port, without a path or credentials. Use HTTPS; "
        "plain HTTP is accepted only for a literal loopback address.",
        messages=(
            "Control base URL is invalid.",
            "Control base URL must be an origin without credentials or a path.",
            "HTTP control endpoints must use a literal loopback address.",
        ),
    ),
    Entry(
        "SBX-CLI-003",
        "An identifier or idempotency key contains characters that cannot be sent.",
        "Copy the lease or operation ID exactly, and use a short idempotency key of plain ASCII "
        "characters.",
        messages=(
            "Control request path is not a safe relative path.",
            "Idempotency key must be a bounded header value.",
            "Idempotency key must be ASCII.",
        ),
    ),
    Entry(
        "SBX-CLI-004",
        "A local file that the command needs is missing or is not an acceptable private file.",
        "For deliver, check the package file: an absolute path to a regular, single-link file "
        "owned by the user running the command, with mode 0600 and at most 1 MiB.",
        messages=(
            "absolute private reference required",
            "private reference unavailable",
            "private reference exceeds bound",
        ),
    ),
    Entry(
        "SBX-CLI-005",
        "The package file is not valid JSON or does not match this delivery, or no collector "
        "image is approved.",
        "Use the frozen package of this exact operation, epoch and target, and set a "
        "digest-pinned collector_image in the operator configuration.",
        messages=("exact package and approved collector image required",),
    ),
    Entry(
        "SBX-CLI-006",
        "The custody directory is missing or is not private.",
        "Create the directory before running deliver. It must be owned by the user running the "
        "command, have mode 0700 and not be a symbolic link.",
        messages=("private existing collector custody directory required",),
    ),
    Entry(
        "SBX-CLI-007",
        "Evidence needed to collect the outputs could not be confirmed.",
        "Keep the output volume, the collector Pod and the custody directory. Confirm that the "
        "Sandbox is quiescent, check the operator and cluster logs, then retry deliver.",
    ),
    Entry(
        "SBX-CLI-008",
        "The connection to control failed. If it broke after the request was sent, control may "
        "still have acted on it.",
        "Check that control is running and that its address and TLS certificate are correct. "
        "Read the recorded operation state, then retry with the same idempotency key.",
        reasons=("control transport unavailable",),
    ),
    Entry(
        "SBX-CLI-009",
        "Control did not answer in time, so the outcome is unknown.",
        "Do not assume that the command failed. Read the recorded operation state, then retry "
        "with the same idempotency key.",
        reasons=("control response deadline exceeded",),
    ),
    Entry(
        "SBX-CLI-010",
        "The server answered with a redirect, which is never followed because the request "
        "carries a credential.",
        "Set the control URL to the final control address instead of one that redirects.",
        reasons=("redirect denied",),
    ),
    Entry(
        "SBX-CLI-011",
        "The answer was not a usable control response.",
        "Check that the control URL reaches Tessera control and not a proxy or login page. The "
        "command may have taken effect, so read the recorded operation state before retrying.",
        reasons=(
            "control response has an invalid content type",
            "control response exceeds its bound",
            "control response is not valid JSON",
            "control response must be a JSON object",
        ),
    ),
    Entry(
        "SBX-CLI-012",
        "An earlier request from this command is still in progress.",
        "Wait for it to finish, read the recorded operation state, then retry with the same "
        "idempotency key.",
        reasons=("control request is still in progress",),
    ),
    Entry(
        "SBX-CLI-013",
        "Control recognised the credential but refused the action.",
        "Check that the command uses the right kind of credential, the assigned worker and the "
        "exact epoch, and that control is not held after a restore.",
        http=(403,),
    ),
    Entry(
        "SBX-CLI-014",
        "Control did not find the lease, operation or Sandbox binding.",
        "Check the ID, that the credential belongs to the same organization and project, and "
        "that the control URL is the right one.",
        http=(404,),
    ),
    Entry(
        "SBX-CLI-015",
        "Control refused the command because of the current state or missing evidence. The "
        "command line does not receive the detailed reason.",
        "Confirm that control has a Sandbox backend, read the recorded operation state and "
        "compare it with the 409 refusals in the troubleshooting guide. Keep the same "
        "idempotency key if you retry.",
        http=(409,),
    ),
    Entry(
        "SBX-CLI-016",
        "Control was busy or failed while handling the command, so the outcome may be unknown.",
        "Check the control service and its logs. Read the recorded operation state, then retry "
        "with the same idempotency key.",
        http=(408, 425, 429, 500, 502, 503, 504),
    ),
    Entry(
        "SBX-CLI-017",
        "Control rejected the form of the request. The command line does not receive the "
        "detailed reason.",
        "Check that the idempotency key has 1 to 128 characters and that the lease or operation "
        "ID was copied exactly. The deliver command makes its own keys, so for deliver check the "
        "control logs instead.",
        http=(400,),
    ),
    # Result phases
    Entry(
        "SBX-PHS-001",
        "The command was recorded, but its effect or the Sandbox state could not be confirmed. "
        "The workload may be running.",
        "Confirm that control has a Sandbox backend and can reach the cluster, then run status "
        "with a new idempotency key. Do not create a replacement or delete the output volume.",
        phases=("uncertain",),
    ),
    Entry(
        "SBX-PHS-002",
        "Cleanup started, but deletion could not be confirmed. Some objects may remain.",
        "Compare the recorded object UIDs with the cluster and reconcile them by hand. Do not "
        "delete an object that has the same name but a different UID.",
        phases=("cleanup_uncertain",),
    ),
    FALLBACK,
)

BY_CODE = {entry.code: entry for entry in CATALOG}

_PRIVATE_FILE = frozenset(BY_CODE["SBX-CLI-004"].messages)
_LOCAL_FILE_ERRNOS = frozenset(
    {errno.ENOENT, errno.EACCES, errno.EPERM, errno.ELOOP, errno.EISDIR, errno.ENOTDIR}
)


def _find(field: str, value: object) -> Entry | None:
    return next((entry for entry in CATALOG if value in getattr(entry, field)), None)


def _message(error: BaseException) -> str | None:
    """The error's single text argument, for comparison only."""
    args = error.args
    return args[0] if len(args) == 1 and isinstance(args[0], str) else None


def _is(error: BaseException, name: str) -> bool:
    # By class name, so this module needs neither the worker package nor its dependencies.
    return any(cls.__name__ == name for cls in type(error).__mro__)


def _private_file_fault(error: BaseException) -> bool:
    if isinstance(error, OSError):
        return error.errno in _LOCAL_FILE_ERRNOS
    return _message(error) in _PRIVATE_FILE


def configuration_code(stage: str, error: BaseException) -> str:
    """The catalog code for a configuration failure; ``stage`` says what was being loaded."""
    if stage == "witness" and _private_file_fault(error):
        stage = "witness-file"
    entry = _find("config", _message(error)) or _find("config", f"stage:{stage}")
    return (entry or BY_CODE["SBX-CFG-001"]).code


def classify_api_response(status: int, detail: object) -> Entry | None:
    """The entry for an API error body, or None when it is not a known Sandbox refusal.

    Nothing in the product calls this: the API returns no guidance codes and the CLI does not
    receive the detail. The tests use it to compare the catalog with the actual refusals.
    """
    for entry in CATALOG:
        if status in entry.statuses and (not entry.details or detail in entry.details):
            return entry
    return None


def classify_cli_failure(error: BaseException) -> Entry | None:
    """The entry for an exception caught by the CLI, or None when it is not recognised."""
    if _is(error, "ControlChannelError"):
        # The reason comes first: a refused redirect also carries a status.
        return _find("reasons", getattr(error, "reason", None)) or _find(
            "http", getattr(error, "status", None)
        )
    message = _message(error)
    if message == REJECTED_CONFIGURATION:
        code = getattr(error, "guidance_code", None)
        return BY_CODE.get(code) or BY_CODE["SBX-CFG-001"]
    known = _find("messages", message) if message is not None else None
    if known is not None:
        return known
    if isinstance(error, json.JSONDecodeError):
        return BY_CODE["SBX-CLI-005"]
    if _private_file_fault(error):
        return BY_CODE["SBX-CLI-004"]
    if _is(error, "SandboxUnsafe"):
        return BY_CODE["SBX-CLI-007"]
    return None


def classify_phase(phase: object) -> Entry | None:
    """The entry for a result phase that makes the CLI exit with status 1, else None."""
    return _find("phases", phase)


def render(entry: Entry) -> str:
    return f"Guidance [{entry.code}]: {entry.meaning} Next step: {entry.next_step}"


def catalog_document() -> dict:
    return {
        "schema": GUIDANCE_SCHEMA,
        "entries": [
            {
                "code": entry.code,
                "meaning": entry.meaning,
                "next_step": entry.next_step,
                "api_statuses": list(entry.statuses),
                "api_details": list(entry.details),
                "phases": list(entry.phases),
            }
            for entry in CATALOG
        ],
    }
