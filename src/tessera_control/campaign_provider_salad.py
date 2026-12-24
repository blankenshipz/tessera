"""The ``salad`` compute provider: a ``salad_route`` plugin over ``SaladStageDriver`` (ADR 0040).

The runner core calls only the ``ComputeProvider`` protocol. This module adapts that
protocol to the Salad stage driver (``campaign_salad``), which keeps every Salad-specific
phase: the stage study scaffold, per-attempt reviews, capability and route steps, outcome
verification, unwind, and settlement. Provider-facing effects stay with the operator-run
executor (``campaign_salad_executor``); nothing here calls Salad. The operator's Salad
profiles come from the ``--campaign-providers`` file (key ``salad_profiles``); without
them the provider is registered but refuses every Salad stage ("specified, not enabled").
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from . import campaign_first_step_requeue as first_step_requeue
from . import provider_trust
from .campaign_delegation import STEP_TABLE
from .campaign_image_pull import DEFAULT_INTERRUPTIBLE_MAX_IMAGE_PULL_BYTES
from .campaign_infra_retry import (
    GUARDIAN_UNAVAILABLE_PRESTART_CLASSES,
    INFRA_SALAD_CUSTODY_UNAVAILABLE,
    INFRA_SALAD_EXECUTOR_LOST,
    INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    INFRA_SALAD_GUARDIAN_LATE,
    INFRA_SALAD_GUARDIAN_UNAVAILABLE,
    INFRA_SALAD_NEVER_ALLOCATED,
    INFRA_SALAD_PROVIDER_READ_FAILED,
    INFRA_SALAD_PROVIDER_READ_UNAVAILABLE,
    INFRA_SALAD_PROVISIONING_OVERRUN,
    INFRA_SALAD_REALLOCATED,
    INFRA_SALAD_RECONCILED_NO_OUTPUT,
    INFRA_SALAD_SAFETY_STOP,
    INFRA_SALAD_START_SILENT,
    INFRA_SALAD_STARTUP_NO_WORK,
    REALLOCATED_PRECUSTODY,
    SAFETY_STOP_CAUSES,
    SALAD_INTERRUPTED,
    closed_stop_cause,
    cost_cap_before_first_call,
    deadline_stop_before_first_call,
    guardian_nothing_after_claim,
    never_allocated_marked,
    provider_read_retryable,
    provisioning_overrun,
    receipt_nothing_ran,
    stalled_before_first_call,
    start_silent_record,
)
from .campaign_models import (
    SALAD_BACKEND,
    SALAD_NOT_PASSED_CLASSES,
    SALAD_RUNTIME,
    SALAD_TARGET,
    SaladStageSpec,
)
from .campaign_providers import (
    ComputeProvider,
    ConfigSection,
    CreateClaim,
    GrantRequest,
    Observation,
    OutputLimits,
    PlacementCapability,
    PrepareResult,
    ProviderDescriptor,
    RunnerServices,
    Settlement,
    get_provider,
    register_provider,
    replace_provider,
)
from .campaign_runner import TERMINAL_ATTEMPT
from .campaign_salad import (
    LATE_BOUND_EVENT,
    PRE_ROUTE_PHASES,
    SaladStageDriver,
    credential_blocked,
    credential_message,
    record_settlement_evidence,
    salad_config,
)
from .campaign_salad_adapter import (
    CUSTODY_KINDS,
    bind_workload,
    input_plan,
    is_late_bound,
    rebound_key,
)
from .campaign_salad_lease_cap import admission_refusal as lease_cap_admission_refusal
from .campaign_salad_stop_retry import not_passed_class
from .campaign_store import SALAD_REFUSAL
from .models import MAX_KUBERNETES_ARGV_ITEMS, ExecutionSpec
from .remote_execution_models import salad_route_window_refusal
from .route_width import ROUTE_WIDTH_ERROR, is_route_width
from .salad_alternate_profiles import operator_chain, profile_order
from .salad_campaign_profiles import (
    PROFILES_SCHEMA,
    SaladCampaignProfile,
    SaladCampaignProfiles,
    cpu_quota_image_refusal,
    stage_has_nonpublic_input,
    vcpu_declaration_refusal,
)
from .salad_exit_watch import FAILURE_CLASS as EXIT_FAILURE_CLASS
from .salad_exit_watch import container_exit_receipt
from .salad_exit_watch import failure_detail as exit_failure_detail
from .salad_guardian_bound import CHARGE_DEADLINE_SECONDS
from .salad_live_check import CANCEL_CAUSE_CLASSES, PRESTART_FAILURE_CLASSES
from .salad_unclaimed import CLAIMS, PROOF, unclaimed_proof
from .salad_workload_contract import COMMAND as SALAD_COMMAND
from .salad_workload_contract import (
    GPU_RUNTIME_V1,
    check_gpu_runtime_inline_rules,
    gpu_runtime_inline_manifest,
    is_image_item,
)
from .sqlite_diagnostics import loop_error_label
from .store import Conflict, Store

PROVIDER_ID = "salad"
# Attempt phases (``campaign_salad``) that occupy one of the executor's route slots: a grant
# not yet leased, then every phase up to and including the running route.
ROUTE_SLOT_PHASES = ("awaiting_lease", *PRE_ROUTE_PHASES, "route_started", "executing")
# The one definition of "occupies a route slot" (ADR 0208), over ``campaign_stage_attempts a``
# left-joined to ``campaign_salad_attempts sa``: a Salad attempt that holds a grant, whose
# status is not terminal (``campaign_runner.TERMINAL_ATTEMPT``) and whose phase is in
# ``ROUTE_SLOT_PHASES`` (no Salad row yet reads as ``awaiting_lease``). Status is excluded by the
# terminal set, not listed, so ``granted`` and ``admitted`` (after ``issue_grant`` and
# ``admit_attempt``), ``reserved``, ``running`` and any later non-terminal status all count.
_TERMINAL = tuple(sorted(TERMINAL_ATTEMPT))
ROUTE_SLOT_SQL = (
    "a.grant_id IS NOT NULL AND a.status NOT IN ({}) ".format(",".join("?" for _ in _TERMINAL))
    + "AND (a.provider_id=? OR sa.attempt_id IS NOT NULL) "
    + "AND COALESCE(sa.phase,'awaiting_lease') IN ({})".format(
        ",".join("?" for _ in ROUTE_SLOT_PHASES)
    )
)


# GPU runtime status-line reasons (workloads/gpu_runtime_v1 ``Failure`` codes) that name a
# custody or input call the guardian refused or could not answer, never the stage's own code:
# the claim or a custody POST (``custody``), the input read (``input_fetch``,
# ``input_unavailable``) and the output plan (``output_plan``). ``entry``/``entry_timeout`` (the
# stage's code failed) and every other reason are not in it.
RUNTIME_CUSTODY_REASONS = frozenset({"custody", "input_fetch", "input_unavailable", "output_plan"})
RUNTIME_ENTRY_REASONS = frozenset({"entry", "entry_timeout"})
RUNTIME_EXIT_SIGNAL = "runtime_exit"

log = logging.getLogger(__name__)


def _input_verification_failed(final: Any) -> bool:
    """ADR 0317: the guardian's own final records that control's bytes for this snapshot failed
    its verification (``input_verification_failed``). A bad input fails the same way on every
    attempt, so no exit-path or reported-failure rule may class a run carrying it as
    retryable infrastructure, whatever other evidence exists."""
    return type(final) is dict and final.get("input_verification_failed") is not None


def _provider_moved_final(final: Any) -> bool:
    """The guardian's own final shows a provider move: ``allocation_uncertain`` (set only by an
    allocation or machine change it could not adopt) with the ``allocation_changed`` stop, or the
    safety service's provider-confirmed close that only an uncertain allocation reaches."""
    from .salad_guardian import RECONCILE_PROVIDER

    if type(final) is not dict or final.get("allocation_uncertain") is not True:
        return False
    return final.get("reason") == "allocation_changed" or (
        final.get("status") == "reconciled" and final.get("reason") == RECONCILE_PROVIDER
    )


# ADR 0264: closed tokens naming the guardian-recorded evidence that the provider moved the run's
# allocation, in the order they are checked (the first that holds is named).
MOVE_EVIDENCE = ("move_record", "machines", "allocation_changed")
# ADR 0264: the runtime's status line could not be read (the tail is unavailable, empty or not
# recorded), custody had begun, and the guardian's record shows a move.
TAIL_UNREADABLE_SIGNAL = "tail_unreadable_reallocated"


def _move_evidence(final: Any) -> str | None:
    """The first ``MOVE_EVIDENCE`` token the guardian's own recorded final supports, else None.

    * ``move_record``: ``_provider_moved_final`` (the strongest record);
    * ``machines``: its closed system-events read saw the group on two or more distinct
      machines (Salad moved the allocation at least once);
    * ``allocation_changed``: its recorded stop reason is the allocation change.

    Only the guardian's final is read, never the live receipt's words, and never exit codes.
    ``allocation_uncertain`` alone is not evidence: the executor's projection defaults a missing
    flag to True (an unclean final), which says nothing about a move."""
    from .salad_events import closed_record

    if type(final) is not dict:
        return None
    if _provider_moved_final(final):
        return "move_record"
    events = closed_record(final.get("start_events"))
    if events is not None and events["outcome"] == "read" and events["machines"] >= 2:
        return "machines"
    if final.get("reason") == "allocation_changed":
        return "allocation_changed"
    return None


def _tail_unreadable(container_log: Any) -> str | None:
    """A closed token when the recorded tail could not show the runtime's last word (none
    recorded, malformed, ``unavailable`` for any closed reason, or ``empty``), else None. A
    tail that was read and holds lines is readable even with no status line in it."""
    from .salad_container_log import closed_container_log

    closed = closed_container_log(container_log)
    if closed is None:
        return "not_recorded"
    if closed["outcome"] == "unavailable":
        return closed["reason"]
    if closed["outcome"] == "empty":
        return "empty"
    return None


def _runtime_exit_on_moved_frame(final: Any, receipt: Any) -> str | None:
    """``infra_salad_reallocated`` detail for a recorded non-zero exit the provider move caused,
    else None (the exit stays ``salad_container_exited_nonzero``, permanent).

    One of:

    * ADR 0224: the guardian's own move record (``_provider_moved_final``), and the runtime's
      last status line in the guardian's log tail names a custody or input refusal
      (``RUNTIME_CUSTODY_REASONS``) with no status line naming ``entry``, or the tail holds no
      runtime status line and the run never began custody (the receipt's ``custody_work_begun``
      is exactly False, from the guardian's status), so the stage's code never ran (signal
      ``runtime_exit``); or
    * ADR 0264: any guardian move evidence (``_move_evidence``: the move record, two or more
      machines in its system-events read, or an ``allocation_changed`` stop reason), the tail
      could not be read at all (``_tail_unreadable``), and the first rule did not apply (signal
      ``tail_unreadable_reallocated``). A crash on a moved allocation is infrastructure unless
      something positively names the stage's own code; the infra retry bound still caps the
      attempts. Only this branch reads the wider evidence, so a readable tail keeps the ADR 0224
      and ADR 0227 rules exactly as they were.

    The tail is untrusted text, so it only narrows what the guardian's record shows: a status
    line naming ``entry``/``entry_timeout`` anywhere, a last failed line naming another
    stage-side reason, or a readable tail with no status line keeps the exit permanent. Without
    move evidence it stays permanent whatever the tail says. Exit codes are never consulted
    (``infra_exit_codes`` is unchanged)."""
    from .salad_container_log import runtime_status_lines

    if _input_verification_failed(final):
        return None
    evidence = _move_evidence(final)
    if evidence is None:
        return None
    moved = evidence == "move_record"
    container_log = final.get("container_log")
    lines = runtime_status_lines(container_log)
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    failed = [line for line in lines if line.get("status") == "failed"]
    last = failed[-1] if failed else None
    begun = receipt.get("custody_work_begun") if type(receipt) is dict else None
    signal = RUNTIME_EXIT_SIGNAL
    if last is not None:
        # The runtime said why it failed: only a custody or input refusal is the move's doing.
        # A pre-claim failure (argv, manifest, fetch, install) is the stage's own, even though
        # custody never began, and a crash loop is what makes the provider move a group.
        if not moved or last.get("reason") not in RUNTIME_CUSTODY_REASONS:
            return None
        step = f", step {last['step']}" if "step" in last else ""
        cause = f"the runtime reported {last['reason']}{step}"
    elif moved and begun is False:
        cause = "custody never began"
    else:
        unreadable = _tail_unreadable(container_log)
        if unreadable is None:
            # A tail that was read and names no status line is not an unreadable one.
            return None
        signal = TAIL_UNREADABLE_SIGNAL
        cause = f"the log tail was unreadable ({unreadable}); move evidence {evidence}"
    return (
        f"{INFRA_SALAD_REALLOCATED}: signal={signal}; the container exited non-zero "
        f"after the provider moved the allocation ({cause}); no record names the stage's own "
        "code as the failure"
        if signal == TAIL_UNREADABLE_SIGNAL
        else f"{INFRA_SALAD_REALLOCATED}: signal={signal}; the container exited non-zero "
        f"after the provider moved the allocation ({cause}); the stage's own code did not fail"
    )[:500]


# ADR 0300: the guardian's first stop causes an exit before custody may carry. The guardian
# records whichever it notices first: the container's own exit, or the new instance id Salad
# gives the group when it restarts the exited container.
EXIT_BEFORE_CUSTODY_STOP_CAUSES = frozenset({"allocation_changed", "container_exited_nonzero"})
# ADR 0303: control's own fence (``control_cancel``) can land before either of them. It is
# accepted only when the events record names exactly one machine (never zero or unknown).
EXIT_BEFORE_CUSTODY_ONE_MACHINE_CAUSES = frozenset({"control_cancel"})
# Exit codes the events record may carry besides the first 1: a later 1 (Salad restarted the
# container and it exited again) or 143 (the platform's SIGTERM after the guardian's stop).
_EXIT_BEFORE_CUSTODY_LATER_CODES = frozenset({1, 143})


def _startup_diagnostics(final: dict, lines: list[dict[str, Any]]) -> str:
    """Diagnostic suffix of an ``infra_salad_exit_before_custody`` detail, else "".

    The runtime's identity-fetch timings from the last status line that carries them, next to
    the guardian's own lead (ADR 0315 decision 8: seconds from running to the first bound
    call). The tail is untrusted, so these only describe; they never select the class."""
    from .salad_container_log import RUNTIME_IDENTITY_COUNTS

    parts = []
    timed = [line for line in lines if any(key in line for key in RUNTIME_IDENTITY_COUNTS)]
    if timed:
        last = timed[-1]
        words = [
            f"{key.removeprefix('identity_')}={last[key]}"
            for key in (*RUNTIME_IDENTITY_COUNTS, "identity_last", "imds")
            if key in last
        ]
        parts.append("runtime identity fetch " + " ".join(words))
    connections = final.get("workload_connections")
    lead = (
        connections.get("first_bound_after_running_seconds") if type(connections) is dict else None
    )
    if type(lead) is int and 0 <= lead <= 1_000_000:
        parts.append(f"guardian first bound call {lead} s after running")
    if not parts:
        return ""
    return "; diagnostic only: " + "; ".join(parts)


def _exit_before_custody(final: Any, receipt: Any) -> str | None:
    """``infra_salad_exit_before_custody`` detail (ADR 0300) for a recorded exit 1 before any
    custody work, else None (today's rules decide).

    All of, from the guardian's own records only (never the container's printed reason):

    * the closed events record was read, names at most one machine (two or more is a real
      move, which keeps ``infra_salad_reallocated``), and its first non-zero exit code is 1
      with every later non-zero code 1 or 143;
    * the guardian's first stop cause (``stop_cause``, else ``reason``) is ``allocation_changed``
      or ``container_exited_nonzero``, or ``control_cancel`` with exactly one machine in the
      events record (ADR 0303), and its frame is closed (``stopped``/``reconciled``);
    * custody never began: the receipt's ``custody_work_begun`` (the guardian's status: begun,
      an input served, an output requested or written) is exactly False;
    * no output was kept: no ``retained_before_move`` record, no receipt output, zero bytes.

    The tail is untrusted and only narrows: a status line naming ``entry``/``entry_timeout``
    contradicts "custody never began" and keeps today's class. Unknown anything is None."""
    from .salad_container_log import runtime_status_lines
    from .salad_events import closed_record

    if type(final) is not dict or type(receipt) is not dict or _input_verification_failed(final):
        return None
    events = closed_record(final.get("start_events"))
    if events is None or events["outcome"] != "read" or events["machines"] > 1:
        return None
    codes = [code for code in events["exit_codes"] if code != 0]
    if not codes or codes[0] != 1 or any(c not in _EXIT_BEFORE_CUSTODY_LATER_CODES for c in codes):
        return None
    cause = final.get("stop_cause") or final.get("reason")
    if cause in EXIT_BEFORE_CUSTODY_ONE_MACHINE_CAUSES:
        if events["machines"] != 1:
            return None
    elif cause not in EXIT_BEFORE_CUSTODY_STOP_CAUSES:
        return None
    if final.get("status") not in ("stopped", "reconciled"):
        return None
    if receipt.get("custody_work_begun") is not False:
        return None
    if final.get("retained_before_move") is not None or receipt.get("outputs"):
        return None
    if receipt.get("output_bytes") not in (None, 0):
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    return (
        f"{INFRA_SALAD_EXIT_BEFORE_CUSTODY}: the container exited with code 1 before any "
        f"custody work began (guardian stop {cause}, {events['machines']} machine(s), no output "
        "kept); a startup failure, not the stage's own code" + _startup_diagnostics(final, lines)
    )[:500]


# ADR 0315: the runtime's closed identity-token failure before custody work. The token fetch is
# the runtime's first step, before any custody call, so the stage's own code cannot have run.
IDENTITY_TIMEOUT_DETAIL = "identity_timeout"
# Every first stop cause the guardian may record for that exit, whichever lands first: the exit,
# Salad's restart (a new instance id), or control's own lease fence (the ADR 0300 race).
IDENTITY_TIMEOUT_STOP_CAUSES = (
    EXIT_BEFORE_CUSTODY_STOP_CAUSES | EXIT_BEFORE_CUSTODY_ONE_MACHINE_CAUSES
)


def _identity_timeout_before_custody(final: Any, receipt: Any) -> str | None:
    """``infra_salad_exit_before_custody`` detail (ADR 0315) for a start-up exit whose runtime
    reported ``failed / custody / identity_timeout`` before any custody work, whichever stop
    cause the guardian recorded first; else None (today's rules decide).

    All of:

    * the guardian's frame is closed (``stopped``/``reconciled``) and its first stop cause is
      ``container_exited_nonzero``, ``allocation_changed`` or ``control_cancel``;
    * custody never began: the receipt's ``custody_work_begun`` (the guardian's status) is
      exactly False, and the final records no workload exit code, no output retained, no
      ``retained_before_move`` and no start-failure loop; no receipt output, zero bytes;
    * the guardian's own container-log read (made only after it saw a non-zero exit) holds a
      runtime status line, the last failed one is ``custody`` with detail ``identity_timeout``,
      and no line names ``entry``/``entry_timeout``;
    * the guardian's final is not its own move record (``_move_evidence`` ``move_record``:
      ``infra_salad_reallocated`` keeps it, whatever the events read says);
    * the events record, when read, names at most one machine (two or more is a real move:
      ``infra_salad_reallocated`` keeps it) and no non-zero exit code other than 1 or 143. An
      events read that answered nothing or could not be made does not veto: the container-log
      record already proves the exit, and the order of the three stop causes no longer decides
      the class.

    Unlike ADR 0300 the status line selects the class here, but only together with the
    guardian's positive "no custody work": the identity fetch precedes every custody call, so no
    stage code can have printed it after running. A workload that forges it gets only the
    bounded startup-pool attempts and no output. Settlement is unchanged."""
    from .salad_container_log import runtime_status_lines
    from .salad_events import closed_record

    if type(final) is not dict or type(receipt) is not dict or _input_verification_failed(final):
        return None
    if final.get("status") not in ("stopped", "reconciled"):
        return None
    cause = final.get("stop_cause") or final.get("reason")
    if cause not in IDENTITY_TIMEOUT_STOP_CAUSES:
        return None
    if receipt.get("custody_work_begun") is not False:
        return None
    if final.get("workload_exit_code") is not None or final.get("output_retained") is True:
        return None
    if final.get("retained_before_move") is not None or final.get("start_failure") is not None:
        return None
    if _receipt_kept_output(receipt) or receipt.get("output_bytes") not in (None, 0):
        return None
    if _move_evidence(final) == "move_record":
        # The guardian's own move record is the strongest evidence: it stays a provider move
        # (``infra_salad_reallocated``) even when the events read is missing.
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if not lines or any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    failed = [line for line in lines if line.get("status") == "failed"]
    if (
        not failed
        or failed[-1].get("reason") != "custody"
        or failed[-1].get("detail") != IDENTITY_TIMEOUT_DETAIL
    ):
        return None
    machines = "unknown"
    raw = final.get("start_events")
    if raw is not None:
        events = closed_record(raw)
        if events is None:
            return None  # a malformed record is never evidence
        if events["outcome"] == "read":
            if events["machines"] > 1:
                return None
            codes = [code for code in events["exit_codes"] if code != 0]
            if any(code not in _EXIT_BEFORE_CUSTODY_LATER_CODES for code in codes):
                return None
            machines = str(events["machines"])
    return (
        f"{INFRA_SALAD_EXIT_BEFORE_CUSTODY}: signal=identity_timeout; the runtime could not get "
        f"its identity token and exited before any custody work began (guardian stop {cause}, "
        f"{machines} machine(s), no output kept); a startup failure, not the stage's own code"
        + _startup_diagnostics(final, lines)
    )[:500]


# Runtime reasons a refused input read or custody call ends with (ADR 0227 safety stops).
RUNTIME_READ_REFUSAL_REASONS = frozenset({"input_fetch", "input_unavailable", "custody"})
# Runtime reasons of the input read itself: the only calls whose read failures the guardian
# records (``workload_read_failures``), so the only ones a read failure can explain.
RUNTIME_INPUT_READ_REASONS = frozenset({"input_fetch", "input_unavailable"})
READ_FAILURE_SIGNAL = "workload_read_failed"


def _runtime_exit_on_read_failures(final: Any) -> str | None:
    """``infra_salad_provider_read_failed`` detail for a recorded non-zero exit on a frame the
    provider did not move, when the guardian refused the run's calls on its own failed provider
    reads; else None (the exit stays permanent).

    Needs the guardian's own final to record at least one authenticated input read (since
    ADR 0315 also an output plan or chunk) it refused
    because its fresh provider read failed or timed out (``workload_read_failures``) and that the
    last call it refused was such a read (``last_refusal_read_failure``: no refusal for another
    reason since), and the runtime's last failed status line in the log tail to name the input
    read (``RUNTIME_INPUT_READ_REASONS``) with no status line naming ``entry``/``entry_timeout``.
    A ``custody`` exit (claim, output plan, upload, failure report, or a runtime-local deadline)
    is never explained by it and stays permanent here. A REPORTED ``input``/``custody`` failure
    (no exit) is a different case, decided by ``_reported_custody_failure`` (ADR 0315; since then
    the guardian also counts output-plan and output-chunk refusals on a failed read).
    The tail is untrusted, so it only narrows the guardian's record. No status line (unavailable,
    unread, sealed or cut) is an unknown cause and stays permanent; exit codes are never read.
    A final carrying ``input_verification_failed`` (ADR 0317) stays permanent: the guardian
    refused control's bytes as a bad input, which no retry fixes."""
    from .salad_container_log import runtime_status_lines

    if type(final) is not dict or _input_verification_failed(final):
        return None
    count = final.get("workload_read_failures")
    if type(count) is not int or count < 1 or final.get("last_refusal_read_failure") is not True:
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    failed = [line for line in lines if line.get("status") == "failed"]
    if not failed or failed[-1].get("reason") not in RUNTIME_INPUT_READ_REASONS:
        return None
    last = failed[-1]
    if last.get("step") not in (None, "manifest", "chunk"):
        return None
    step = f", step {last['step']}" if "step" in last else ""
    return (
        f"{INFRA_SALAD_PROVIDER_READ_FAILED}: signal={READ_FAILURE_SIGNAL}; the container exited "
        f"non-zero after the guardian refused {count} workload call(s) on failed provider reads "
        f"(the runtime reported {last['reason']}{step}); the stage's own code did not fail"
    )[:500]


GUARDIAN_LATE_SIGNAL = "workload_request_late"
# ADR 0293: the latest late custody call must fall at most this long before the guardian's first
# recorded stop of the frame: the runtime's whole keyed custody budget (90 s), then up to the
# exit watch's longest read interval (240 s) before the guardian sees the exit, plus 30 s for the
# read itself and loop pacing. A late call earlier in the frame's life never explains a later
# exit.
GUARDIAN_LATE_WINDOW_SECONDS = 360


def _receipt_kept_output(receipt: Any) -> bool:
    """Whether the live receipt says any output was kept (fail closed: unreadable is kept)."""
    if type(receipt) is not dict:
        return receipt is not None
    cancel = receipt.get("control_cancel")
    return bool(
        receipt.get("status") == "passed"
        or receipt.get("outputs")
        or receipt.get("output_sha256") is not None
        or (type(cancel) is dict and cancel.get("output_retained") is True)
    )


def _runtime_exit_on_late_guardian(final: Any, receipt: Any) -> str | None:
    """ADR 0293: ``infra_salad_guardian_late`` detail for a recorded non-zero exit with runtime
    reason ``custody`` on a frame the guardian itself recorded answering late; else None.

    Needs the guardian's own final to record at least one of this frame's own authenticated
    begin-once/retain calls answered late (``workload_late``: served after the loop left its
    listener unattended on its own work past the client timeout, or refused on a stale
    heartbeat), the latest of them with no later call served on time since (approximately the
    frame's last authenticated call) and at most
    GUARDIAN_LATE_WINDOW_SECONDS before the guardian's first recorded stop
    (``workload_late_lead_seconds``), no output kept (neither the final nor the live
    receipt names one), and the runtime's last failed status line in the log tail to name
    ``custody`` with no status line naming ``entry``/``entry_timeout``. The tail is untrusted and
    only narrows the guardian's record: the runtime's text alone never classes an exit."""
    from .salad_container_log import runtime_status_lines

    if type(final) is not dict or _input_verification_failed(final):
        return None
    late = final.get("workload_late")
    if type(late) is not int or late < 1:
        return None
    lead = final.get("workload_late_lead_seconds")
    if type(lead) is not int or not 0 <= lead <= GUARDIAN_LATE_WINDOW_SECONDS:
        return None
    if final.get("retained_before_move") is not None or _receipt_kept_output(receipt):
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    failed = [line for line in lines if line.get("status") == "failed"]
    if not failed or failed[-1].get("reason") != "custody":
        return None
    step = f", step {failed[-1]['step']}" if "step" in failed[-1] else ""
    return (
        f"{INFRA_SALAD_GUARDIAN_LATE}: signal={GUARDIAN_LATE_SIGNAL}; the container exited "
        f"non-zero at a custody call{step} after the guardian recorded answering {late} "
        f"custody call(s) late, the last {lead} s before its first recorded stop; no output "
        "was kept; the stage's own code did not fail"
    )[:500]


# ADR 0315: the reported failures (POST /v1/workload/failed) of the custody channel itself. A
# reported failure carries the runtime's closed reason in the guardian's first stop cause; only
# these can come from the channel rather than the stage's code (``entry``, ``entry_timeout``,
# ``output``, ``manifest``, ``install`` never can). ``input_fetch`` (ADR 0317) is the input
# transport reason a rebuilt runtime image reports apart from a bad input.
REPORTED_CUSTODY_STOP_CAUSES = frozenset(
    {"workload_failed:input", "workload_failed:input_fetch", "workload_failed:custody"}
)
CUSTODY_UNAVAILABLE_SIGNAL = "custody_channel_failed"


def reported_custody_reason(final: Any, receipt: Any) -> str | None:
    """The runtime's closed reason (``input``, ``input_fetch`` or ``custody``) when the
    guardian's own final says the frame's first stop was the runtime's accepted report of a
    custody-channel failure, with no workload exit code, no output kept (final or receipt) and
    no status line naming ``entry``/``entry_timeout`` in any log tail; else None. The shared gate
    of ``_reported_custody_failure`` (ADR 0315) and the bounded resubmission (ADR 0328)."""
    from .salad_container_log import runtime_status_lines

    if type(final) is not dict:
        return None
    cause = final.get("stop_cause")
    if cause not in REPORTED_CUSTODY_STOP_CAUSES:
        return None
    if final.get("workload_exit_code") is not None or final.get("output_retained") is True:
        return None
    if final.get("retained_before_move") is not None or _receipt_kept_output(receipt):
        return None
    if type(receipt) is dict and receipt.get("output_bytes") not in (None, 0):
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    return cause.split(":", 1)[1]


def _reported_custody_failure(final: Any, receipt: Any) -> str | None:
    """ADR 0315: ``infra_salad_custody_unavailable`` detail for a REPORTED ``input``/``custody``
    (ADR 0317: or ``input_fetch``) failure the guardian's own record explains; else None (the
    attempt keeps its class).

    A runtime whose failure report was accepted does not exit (it waits for the guardian's
    stop), so the exit rules above never see it. Needs the guardian's first stop cause to be
    ``workload_failed:input``, ``:input_fetch`` or ``:custody``, no workload exit code recorded, no
    output kept (final or receipt), no status line naming ``entry``/``entry_timeout`` in any log
    tail, and one guardian-side record of trouble on the custody channel:

    - ``read``: it refused at least one of the run's authenticated calls on a failed provider
      read (``workload_read_failures``) and its last refusal was such a read
      (``last_refusal_read_failure``);
    - ``provider_unknown``: its last recorded refusal is ``provider_unknown`` and it recorded a
      provider read failure of its own shortly before it (the executor's projection keeps
      ``last_refusal_provider_unknown`` only for a failure at most 300 s before the refusal; an
      older guardian counted only input reads; the advisory refusal code alone, or with a read
      failure from long before, is never enough);
    - ``late``: it answered this frame's custody call late within GUARDIAN_LATE_WINDOW_SECONDS of
      its first stop (ADR 0293);
    - ``read`` also (ADR 0328) when the last counted read failure fell at most
      GUARDIAN_LATE_WINDOW_SECONDS before its first stop and no content refusal followed it
      (``read_failure_lead_seconds``), whatever other refusal came later;
    - ``output_stall`` (``custody`` only, ADR 0328): it answered at least one of the frame's
      authenticated output-plan or output-chunk calls late on its own clock (``output_stall``:
      ``late`` or ``cut_off``), the last at most GUARDIAN_LATE_WINDOW_SECONDS before its first
      stop, and it refused no output call of the frame for its content (``content_refused`` 0);
    - ``input_cut_off`` (``input`` or ``input_fetch``): it served at least one input range but
      fewer than the verified manifest plans, AND it cut off at least one reply to an input call
      mid-write (``workload_connections.input_cut_off``; cut-offs on other paths, e.g. an output
      chunk earlier in the run, are not counted, and an older guardian without the count gives
      no evidence): a stall on its side of the pull;
    - ``heartbeat_stale`` (``input_fetch`` only, ADR 0315 amendment): the pull is short as for
      ``incomplete_pull`` below (``0 <= served < planned``, so the entry never started) and the
      guardian refused at least one of the run's authenticated input calls only because the
      platform's own controller heartbeat was stale (``input_heartbeat_refusals``, answered
      503). It only names the likely cause of a failure ``incomplete_pull`` already proves
      transient; a complete pull is never made retryable by it;
    - ``incomplete_pull`` (``input_fetch`` only, ADR 0317): the guardian recorded the pull
      (``input_pull``) with fewer ranges served than planned (``0 <= served < planned``). The
      entry starts only after a complete pull, so the guardian's own count proves the stage's
      code never ran and cannot have posted the report itself.

    For ``input`` an incomplete pull alone is never evidence: the runtime folds ``input_chunk``,
    ``input_file`` and ``input_size`` (integrity checks made during the pull, e.g. a corrupt
    middle chunk) into the same ``input`` report, and those fail the same way on every retry.
    ``input_fetch`` rules that out by itself (a rebuilt runtime image sends it only for a
    transport failure or a definite refusal of an input call), with one exception the guardian
    records itself: ``input_verification_failed``. The guardian answers a definite refusal when
    the bytes control returned fail its own verification (a corrupt stored chunk, a manifest
    that does not match the approved digest), and the runtime reports that refusal as
    ``input_fetch`` too. A bad input fails the same way on every attempt, so with that record an
    ``input`` or ``input_fetch`` report is never retryable, whatever other evidence exists.
    """
    reason = reported_custody_reason(final, receipt)
    if reason is None:
        return None
    if reason in ("input", "input_fetch") and _input_verification_failed(final):
        return None
    evidence = None
    count = final.get("workload_read_failures")
    late = final.get("workload_late")
    lead = final.get("workload_late_lead_seconds")
    pull = final.get("input_pull")
    served = pull.get("served") if type(pull) is dict else None
    planned = pull.get("planned") if type(pull) is dict else None
    connections = final.get("workload_connections")
    cut_off = connections.get("input_cut_off") if type(connections) is dict else None
    read_lead = final.get("read_failure_lead_seconds")
    heartbeat_refusals = final.get("input_heartbeat_refusals")
    stall = final.get("output_stall")
    stall = stall if type(stall) is dict else {}
    stall_late, stall_cut = stall.get("late"), stall.get("cut_off")
    stall_lead = stall.get("lead_seconds")
    if type(count) is int and count >= 1 and final.get("last_refusal_read_failure") is True:
        evidence = f"read ({count} call(s) refused on failed provider reads)"
    elif (
        type(count) is int
        and count >= 1
        and type(read_lead) is int
        and 0 <= read_lead <= GUARDIAN_LATE_WINDOW_SECONDS
    ):
        # ADR 0328: a later refusal for another reason no longer erases the read failure; the
        # guardian gives the lead only when no content refusal followed it.
        evidence = (
            f"read ({count} call(s) refused on failed provider reads, the last {read_lead} s "
            "before its stop)"
        )
    elif final.get("last_refusal_provider_unknown") is True:
        evidence = "provider_unknown (its last refusal, after its own failed provider read)"
    elif (
        type(late) is int
        and late >= 1
        and type(lead) is int
        and 0 <= lead <= GUARDIAN_LATE_WINDOW_SECONDS
    ):
        evidence = f"late ({late} custody call(s) answered late, {lead} s before its stop)"
    elif (
        reason == "custody"
        and type(stall_late) is int
        and type(stall_cut) is int
        and (stall_late >= 1 or stall_cut >= 1)
        and stall.get("content_refused") == 0
        and type(stall_lead) is int
        and 0 <= stall_lead <= GUARDIAN_LATE_WINDOW_SECONDS
    ):
        evidence = (
            f"output_stall ({stall_late} output call(s) answered late, {stall_cut} of the "
            f"replies cut off, the last {stall_lead} s before its stop)"
        )
    elif (
        reason in ("input", "input_fetch")
        and type(served) is int
        and type(planned) is int
        and 1 <= served < planned
        and type(cut_off) is int
        and cut_off >= 1
    ):
        evidence = (
            f"input_cut_off ({served} of {planned} input ranges served, {cut_off} input "
            "repl(ies) cut off mid-write)"
        )
    elif (
        reason == "input_fetch"
        and type(heartbeat_refusals) is int
        and 1 <= heartbeat_refusals <= 1_000_000
        and type(served) is int
        and type(planned) is int
        and 0 <= served < planned
    ):
        evidence = (
            f"heartbeat_stale ({served} of {planned} input ranges served, {heartbeat_refusals} "
            "input call(s) refused on the platform's stale controller heartbeat)"
        )
    elif (
        reason == "input_fetch"
        and type(served) is int
        and type(planned) is int
        and 0 <= served < planned
    ):
        evidence = f"incomplete_pull ({served} of {planned} input ranges served)"
    if evidence is None:
        return None
    return (
        f"{INFRA_SALAD_CUSTODY_UNAVAILABLE}: signal={CUSTODY_UNAVAILABLE_SIGNAL}; the runtime "
        f"reported {reason} and the guardian's own record shows {evidence}; no exit code, no "
        "output kept; the stage's own code did not fail"
    )[:500]


def _runtime_exit_after_safety_stop(final: Any) -> str | None:
    """``infra_salad_safety_stop`` detail for a recorded non-zero exit that followed the safety
    plane's own stop (ADR 0227 item 3), else None (the exit stays permanent).

    The guardian's first stop cause on the recorded final is a safety-plane cause
    (``SAFETY_STOP_CAUSES``, e.g. ``provider_unavailable`` after its post-start read window), and
    the runtime's last failed status line names an input or custody refusal: once the frame is
    stopping every workload call is refused, and the runtime exits 1 before the platform's kill
    (start events ``[1, 143]``). No status line naming ``entry``/``entry_timeout`` anywhere; no
    status line at all is an unknown cause and stays permanent."""
    from .salad_container_log import runtime_status_lines

    if _input_verification_failed(final):
        return None
    if type(final) is not dict or final.get("safety_stop_cause") not in SAFETY_STOP_CAUSES:
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if any(line.get("reason") in RUNTIME_ENTRY_REASONS for line in lines):
        return None
    failed = [line for line in lines if line.get("status") == "failed"]
    if not failed or failed[-1].get("reason") not in RUNTIME_READ_REFUSAL_REASONS:
        return None
    return (
        f"{INFRA_SALAD_SAFETY_STOP}: the Salad safety plane stopped the route "
        f"({final['safety_stop_cause']}); the container then exited non-zero on a refused "
        f"{failed[-1]['reason']} call; not evidence about the stage"
    )[:500]


# ADR 0335: the guardian's first stop causes a runtime exit at its begin-once claim may carry:
# the container's own exit, or control's lease fence racing it (one machine only). A Salad
# restart (``allocation_changed``) is excluded: a second run of the container hides the first.
CLAIM_STEP_EXIT_STOP_CAUSES = frozenset({"container_exited_nonzero", "control_cancel"})
# Non-zero exit codes the events record may carry: the runtime's own 1, then at most the
# platform's SIGTERM after the guardian's stop. A later 1 (a restarted container) is excluded.
_CLAIM_STEP_EXIT_CODES = ([1], [1, 143])
CLAIM_STEP_EXIT_SIGNAL = "claim_step_exit"
# ADR 0335: the guardian's last workload refusal codes that can only mean "the claim was not
# granted for reasons on the guardian's side": a binding/identity/heartbeat/deadline refusal
# (``workload_rejected``), a transient custody refusal (``custody_transient``), and begin-once's
# own transient provider read failure or timeout (ADR 0336: ``provider_unknown``,
# ``service_deadline``). Anything else keeps the exit permanent, in particular
# ``operation_consumed`` (a second begin: the first may have run the stage), ``internal``,
# ``exposure_fenced``, ``provider_identity_changed``, ``assignment_missing`` and
# ``invalid_code``.
CLAIM_STEP_EXIT_REFUSALS = frozenset(
    {"workload_rejected", "custody_transient", "provider_unknown", "service_deadline"}
)


def _runtime_exit_at_claim(final: Any, receipt: Any) -> str | None:
    """ADR 0335: ``infra_salad_custody_unavailable`` detail for a recorded exit of the GPU
    runtime at its begin-once claim, before any stage code ran; else None (the exit keeps its
    class, ``salad_container_exited_nonzero``, permanent).

    The runtime runs the stage only after a successful claim (``_run_claimed``), and a failed
    claim is raised outside the reporting ``try``, so it prints ``failed / custody / step claim``
    and exits 1 without a report. The guardian may already have committed ``begun`` (a lost reply
    followed by a refused keyed replay), so ``custody_work_begun`` is True and ADR 0300 misses it.

    All of, from the guardian's own records:

    * the frame is closed (``stopped``/``reconciled``), its first stop cause is
      ``container_exited_nonzero`` or ``control_cancel``, and the final is not the guardian's own
      move record;
    * the closed events record was read, names exactly one machine, and its non-zero exit codes
      are exactly ``[1]`` or ``[1, 143]``;
    * the guardian refused at least one workload call, and its last refusal is one of
      CLAIM_STEP_EXIT_REFUSALS (the receipt's ``guardian_last_workload_refusal``);
    * nothing past the claim: no workload exit code (no failure report), no output retained, no
      ``retained_before_move``, no start-failure loop, no ``output_stall`` record (no output call
      answered late, cut off or refused), no input range served, no input verification failure;
      no receipt output, zero output bytes.

    The tail is untrusted and only narrows: it must hold at least one runtime status line and
    every one of them must be ``failed`` / ``custody`` / step ``claim`` with no ``exit_code``
    (so no ``entry``/``entry_timeout``, no other step, no ``retained`` line). Any other step
    (``output_plan``, ``manifest``, ``chunk``, ``upload``), any other reason, or an unread tail
    keeps the exit permanent."""
    from .salad_container_log import runtime_status_lines
    from .salad_events import closed_record

    if type(final) is not dict or type(receipt) is not dict or _input_verification_failed(final):
        return None
    if final.get("status") not in ("stopped", "reconciled"):
        return None
    cause = final.get("stop_cause") or final.get("reason")
    if cause not in CLAIM_STEP_EXIT_STOP_CAUSES or _move_evidence(final) == "move_record":
        return None
    events = closed_record(final.get("start_events"))
    if events is None or events["outcome"] != "read" or events["machines"] != 1:
        return None
    if [code for code in events["exit_codes"] if code != 0] not in _CLAIM_STEP_EXIT_CODES:
        return None
    refusal = receipt.get("guardian_last_workload_refusal")
    if type(refusal) is not str or refusal not in CLAIM_STEP_EXIT_REFUSALS:
        return None
    if final.get("workload_exit_code") is not None or final.get("output_retained") is True:
        return None
    if final.get("retained_before_move") is not None or final.get("start_failure") is not None:
        return None
    if final.get("output_stall") is not None:
        return None
    pull = final.get("input_pull")
    if pull is not None and (type(pull) is not dict or pull.get("served") != 0):
        return None
    if _receipt_kept_output(receipt) or receipt.get("output_bytes") not in (None, 0):
        return None
    lines = runtime_status_lines(final.get("container_log"))
    if not lines or any(
        line.get("status") != "failed"
        or line.get("reason") != "custody"
        or line.get("step") != "claim"
        or "exit_code" in line
        for line in lines
    ):
        return None
    return (
        f"{INFRA_SALAD_CUSTODY_UNAVAILABLE}: signal={CLAIM_STEP_EXIT_SIGNAL}; the runtime exited "
        f"with code 1 at its begin-once claim (custody, step claim) after the guardian refused a "
        f"workload call ({refusal}); guardian stop {cause}, one machine, no stage entry, no "
        "output; the stage's own code did not run"
    )[:500]


def route_slot_params() -> tuple[str, ...]:
    """Bind values for ``ROUTE_SLOT_SQL``, in order."""
    return (*_TERMINAL, PROVIDER_ID, *ROUTE_SLOT_PHASES)


# ``unknown`` is terminal for the count above, but it is a verdict about evidence, not about the
# route: the route may still be running on Salad. So an ``unknown`` Salad attempt that holds a
# grant and has a route keeps its slot until control's own route record confirms the route
# ended (``route_end_confirmed``), fail closed (ADR 0208 addendum). A reconcile that moves the
# attempt out of ``unknown`` frees it as any terminal status does. ADR 0233: the slot rule reads
# the grant, in a campaign of any status: once the grant is ``reconciled`` (a person, or the
# retryable route on control's own guardian read, closed it) the attempt holds no slot, even
# before the runner's next pass settles it (``campaign_reconciled_unknown``). Any other grant
# status, or a missing grant row, keeps the slot. An unsettled attempt whose terminal status was
# kept (H-21) but whose phase is ``unknown`` (a claimed route end unconfirmed) holds it the same
# way.
UNKNOWN_ROUTE_SQL = """SELECT sa.route_id, a.id AS attempt_id, a.campaign_id
    FROM campaign_stage_attempts a
    JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
    LEFT JOIN execution_grants g ON g.id=a.grant_id
    WHERE a.grant_id IS NOT NULL AND sa.route_id IS NOT NULL
    AND (a.status='unknown' OR (sa.phase='unknown' AND a.settled_cents IS NULL))
    AND COALESCE(g.status, '') <> 'reconciled'"""
# Why a slot is held (``slot_holders``): a live route, or an unknown attempt whose grant is
# unreconciled and whose route end control has not confirmed.
SLOT_HELD_ROUTE = "route_active"
SLOT_HELD_UNKNOWN = "unknown_unreconciled_route_unconfirmed"


def route_end_confirmed(state: Mapping[str, Any] | None) -> bool:
    """True only when the route's latest state shows the Salad route stopped: for a
    reallocated route, the provider's own read of the stopped group (ADR 0149); otherwise
    termination confirmed, provider status ``stopped`` and a provider readback, the same
    precondition ``verify_outcome`` reads. A missing or unreadable state is not confirmed."""
    from .salad_termination import provider_termination

    if not isinstance(state, Mapping):
        return False
    if state.get("reallocated") is True:
        return provider_termination(dict(state)).confirmed
    receipts = state.get("receipts")
    return (
        state.get("termination_confirmed") is True
        and state.get("provider_status") == "stopped"
        and isinstance(receipts, list)
        and any(isinstance(r, Mapping) and r.get("provenance") == "provider" for r in receipts)
    )


def unknown_route_slot_holders(rt: RunnerServices) -> list[dict[str, Any]]:
    """``unknown`` Salad attempts that hold a slot: grant not reconciled and route end not
    confirmed by control. One ``{attempt_id, campaign_id, reason}`` per holder."""
    from .route_state_lookup import ROUTE_LATEST_STATE_SQL

    held: list[dict[str, Any]] = []
    for row in rt.rows(UNKNOWN_ROUTE_SQL):
        state = rt.one(
            ROUTE_LATEST_STATE_SQL,
            (row["route_id"],),
        )
        try:
            parsed = None if state is None else json.loads(state["payload_json"])
        except (TypeError, ValueError):
            parsed = None
        if not route_end_confirmed(parsed):
            held.append(
                {
                    "attempt_id": row["attempt_id"],
                    "campaign_id": row["campaign_id"],
                    "reason": SLOT_HELD_UNKNOWN,
                }
            )
    return held


def unknown_route_holders(rt: RunnerServices) -> int:
    """``unknown`` Salad attempts whose grant is unreconciled and whose route end control has
    not confirmed (they hold a slot)."""
    return len(unknown_route_slot_holders(rt))


RUNTIME = SALAD_RUNTIME
# Salad's custody total (``MAX_TOTAL_OUTPUT_BYTES``) and per-stage file cap.
OUTPUT_LIMITS = OutputLimits(
    max_files=16, max_total_bytes=16 * 1024 * 1024, max_file_bytes=16 * 1024 * 1024
)
# The step set is ADR 0038's table: Salad adds the study, decision, capability and route
# steps to the core ones. The table is closed; a plugin never adds a step.
# Salad stages carry their own bound program gate; the generic split-binding, metric and
# evidence-row steps (ADR 0049, ADR 0052) are not delegated to them. ``record_provider_fetch``
# (ADR 0097) is: control reads a Salad stage's fetch rows from its retained output.json.
DELEGABLE_STEPS = frozenset(STEP_TABLE) - {
    "bind_split",
    "record_gate_metric",
    "ingest_evidence_rows",
}


def _salad_config(stage: Any) -> SaladStageSpec | None:
    """The stage's Salad fields, or None when the stage carries none."""
    found = getattr(stage, "salad", None) or getattr(stage, "provider_config", None)
    return salad_config(stage) if found else None


PUBLIC_ARTIFACT_MISMATCH = "public_artifact_contract_mismatch"
PUBLIC_ARTIFACT_DELIVERY = "public_artifact_input_delivery"
PUBLIC_ARTIFACT_CACHE = "public_artifact_cache_mismatch"
PUBLIC_ARTIFACT_CACHE_INLINE = "public_artifact_cache_needs_inline_manifest"


def public_pins(stage: Any) -> tuple[list[tuple[str, str, int]], list[str]] | None:
    """The stage's ``public_artifact`` pins as ``(sorted (url, sha256, max_bytes) rows, sorted
    redirect hosts)`` (ADR 0097), or None when it has none. Reads both the normalized input
    (``public_files``) and the spec source (``files``)."""
    rows: list[tuple[str, str, int]] = []
    hosts: set[str] = set()
    found = False
    for source in getattr(stage, "inputs", ()):
        if getattr(source, "kind", None) != "public_artifact":
            continue
        found = True
        files = getattr(source, "public_files", None)
        if files is None or (not files and getattr(source, "files", None)):
            files = [(f.name, f.url, f.sha256, f.max_bytes) for f in source.files]
        rows += [(url, sha, size) for _name, url, sha, size in files]
        hosts |= set(source.redirect_hosts)
    return (sorted(rows), sorted(hosts)) if found else None


def public_cache_flags(stage: Any) -> dict[tuple[str, str, int], bool]:
    """Whether the approved spec asks the provider to cache each pinned file (ADR 0097), by
    ``(url, sha256, max_bytes)``. The flag is per source and applies to every file of it."""
    flags: dict[tuple[str, str, int], bool] = {}
    for source in getattr(stage, "inputs", ()):
        if getattr(source, "kind", None) != "public_artifact":
            continue
        files = getattr(source, "public_files", None)
        if files is None or (not files and getattr(source, "files", None)):
            files = [(f.name, f.url, f.sha256, f.max_bytes) for f in source.files]
        for _name, url, sha, size in files:
            flags[(url, sha, size)] = bool(getattr(source, "cache", False))
    return flags


def _cache_refusal(stage: Any, config: SaladStageSpec) -> str | None:
    """The provider-side cache is something a person approves with the spec and sees in the
    reviewed manifest: the manifest's per-file ``cache`` flag must equal the spec source's, in
    both directions. A manifest read from the input cannot be inspected at plan time, so a spec
    that asks for caching needs an inline manifest."""
    wanted = public_cache_flags(stage)
    workload = config.workload
    if getattr(workload, "runtime", None) != GPU_RUNTIME_V1:
        return PUBLIC_ARTIFACT_CACHE_INLINE if any(wanted.values()) else None
    try:
        manifest = gpu_runtime_inline_manifest(workload)
    except ValueError:
        manifest = None
    if manifest is None:
        return PUBLIC_ARTIFACT_CACHE_INLINE if any(wanted.values()) else None
    seen: set[tuple[str, str, int]] = set()
    for item in manifest["fetches"]:
        if not isinstance(item, dict) or "url" not in item:
            continue
        key = (item.get("url"), item.get("sha256"), item.get("max_bytes"))
        flag = item.get("cache", False)
        if type(flag) is not bool or flag != wanted.get(key, False):
            return PUBLIC_ARTIFACT_CACHE
        seen.add(key)
    if any(flag and key not in seen for key, flag in wanted.items()):
        return PUBLIC_ARTIFACT_CACHE  # a cached pin the reviewed manifest does not carry
    return None


def public_artifact_refusal(stage: Any, config: SaladStageSpec) -> str | None:
    """Closed reason when the workload contract does not carry exactly the spec's pinned
    public files and redirect hosts, else None (ADR 0097). The contract's fetch rows are what
    the in-container runtime may download, so a reviewer-approved spec can fetch nothing else."""
    pins = public_pins(stage)
    if pins is None:
        return None
    egress = config.workload.egress
    contract_rows = sorted((f.url, f.sha256, f.max_bytes) for f in egress.fetches)
    if contract_rows != pins[0] or sorted(egress.redirect_hosts) != pins[1]:
        return PUBLIC_ARTIFACT_MISMATCH
    sources = [getattr(s, "kind", None) for s in stage.inputs]
    if config.workload.input is not None and not set(sources) & set(CUSTODY_KINDS):
        return PUBLIC_ARTIFACT_DELIVERY  # a snapshot the contract expects is never delivered
    if stage_has_nonpublic_input(stage) and config.workload.runtime == GPU_RUNTIME_V1:
        # Private data is pulled only after begin-once; a manifest read from that input would
        # fetch after the private snapshot is materialized. Only an inline manifest fetches first.
        if gpu_runtime_inline_manifest(config.workload) is None:
            return PUBLIC_ARTIFACT_MISMATCH
    return _cache_refusal(stage, config)


def admitted_nonpublic_input(connection: sqlite3.Connection, stage: Any) -> bool:
    """Admission-time form of ``stage_has_nonpublic_input`` (ADR 0040 section 4) over every
    input kind, read against the store. A snapshot is public only when its live admission
    basis is ``public_only`` (recorded public and carrying no approved code); a pinned
    ``public_artifact`` is fetched by digest on the provider (ADR 0097) and is never private.
    Every other kind (a stage output, an ``artifact`` or ``artifact_folder`` pin, a chained
    receipt reference) and any unknown kind counts as non-public, as does a ``send_classes``
    naming a class other than ``public``: unknown fails closed. Spec validation already refuses a
    non-snapshot input that declares hosts; this check mainly covers ``check_stage`` paths that
    skip re-validation and snapshots whose recorded state differs from the spec."""
    for source in getattr(stage, "inputs", ()):
        kind = getattr(source, "kind", None)
        if kind == "public_artifact":
            continue
        if kind != "snapshot":
            return True
        snapshot_id = getattr(source, "snapshot_id", None)
        if not isinstance(snapshot_id, str) or not snapshot_id:
            return True
        if provider_trust.admission_basis(connection, snapshot_id) != "public_only":
            return True
    return any(c != "public" for c in (getattr(stage, "send_classes", None) or ()))


def _hosts_declared(config: SaladStageSpec) -> bool:
    egress = config.workload.egress
    return bool(egress.fetches or egress.redirect_hosts)


# A Salad attempt in one of these phases ran, or may have run, past the provider create: it
# is never reconciled automatically as unclaimed (ADR 0157).
def _receipt_sent_nothing(row: Mapping[str, Any]) -> bool:
    """True when the attempt's live receipt names no provider resource and did not pass.

    Such a receipt is an honest report, not evidence of a provider effect (ADR 0205): whether
    a create or start was sent is then decided only by control's own claim and route records
    (``unclaimed_proof``), exactly as for an attempt with no receipt."""
    try:
        receipt = json.loads(row["live_receipt_json"])
    except (TypeError, ValueError):
        return False
    return (
        type(receipt) is dict
        and receipt.get("status") != "passed"
        and not receipt.get("provider_id")
        and receipt.get("create_rejection") is None
    )


UNCLAIMABLE_PHASES = frozenset(
    {"executing", "outcome_recorded", "awaiting_charge", "settled", "unclaimed"}
)


def _driver_cancel_class(live_receipt_json: Any) -> str | None:
    """The stored live receipt's ``cancel_cause.class`` when it is a closed
    ``CANCEL_CAUSE_CLASSES`` token, else None (no receipt, no cause, unknown token or
    malformed JSON). Read-only; never raises."""
    if not isinstance(live_receipt_json, str):
        return None
    try:
        receipt = json.loads(live_receipt_json)
    except (ValueError, RecursionError):
        return None
    cause = receipt.get("cancel_cause") if isinstance(receipt, dict) else None
    token = cause.get("class") if isinstance(cause, dict) else None
    return token if isinstance(token, str) and token in CANCEL_CAUSE_CLASSES else None


class CredentialBlocked(Conflict):
    """A 409 for a stage whose provider credential cannot be used (placement skips such a
    candidate as ``credential_unavailable``; submit and approval show the message)."""

    def __init__(self, message: str, state: dict[str, Any]) -> None:
        super().__init__(message)
        self.credential_state = state


def _check_fallbacks_reach_profiles(stage: Any, order: tuple[str, ...]) -> None:
    """A move to the next listed profile happens only before any possible start and is bounded
    by ``retry.max_class_fallbacks`` (ADR 0060 addendum, strict rule): it never spends a
    scientific attempt. A stage that lists alternates with that bound at 0 could never reach
    them, so it is refused at submit instead of approving profiles nothing can use."""
    retry = getattr(stage, "retry", None)
    if len(order) > 1 and retry is not None and retry.max_class_fallbacks < 1:
        raise Conflict(
            f"Salad stage lists {len(order) - 1} alternate profile(s) but "
            "retry.max_class_fallbacks is 0: set it to at least 1 (a move to the next profile "
            "happens only after an attempt that provably never started and spent nothing)."
        )


class SaladRouteProvider:
    descriptor = ProviderDescriptor(
        provider_id=PROVIDER_ID,
        kind="salad_route",
        runtimes=frozenset({RUNTIME}),
        target=SALAD_TARGET,
        billable=True,
        third_party=True,
        delegable_steps=DELEGABLE_STEPS,
        output_limits=OUTPUT_LIMITS,
        worker_principal_id="",
        # Interruptible capacity: a conservative default; a campaign profile may change it.
        max_image_pull_bytes=DEFAULT_INTERRUPTIBLE_MAX_IMAGE_PULL_BYTES,
    )
    config_model = SaladStageSpec

    def __init__(
        self,
        profiles: SaladCampaignProfiles | None = None,
        credential_directory: str | None = None,
        guardian_reader: Any = None,
        manifest_size_reader: Callable[[str], int | None] | None = None,
        route_width: int | None = None,
        settled_group_cleanup: bool = True,
        guardian_frames: int = 1,
        charge_deadline_seconds: int = CHARGE_DEADLINE_SECONDS,
        first_step_requeue_minutes: int | None = None,
    ) -> None:
        # ADR 0308: the operator's ``salad_first_step_requeue_minutes`` (None: off, the
        # default). Read by the campaign runner only; it never raises a cap.
        self.first_step_requeue_minutes = first_step_requeue_minutes
        # ADR 0284: the charge deadline handed to the stage driver (the operator's
        # ``salad_charge_deadline_seconds``; the default is the ADR 0216 constant).
        self.charge_deadline_seconds = charge_deadline_seconds
        # The Salad guardian's ``max_open_billable_frames`` as the operator records it for
        # control (``salad_guardian_max_open_billable_frames``, default 1). Only the adapter's
        # hold estimate reads it, to charge the same admission gap the guardian charges; it
        # never widens a cap or admits anything by itself.
        self.guardian_frames = guardian_frames
        # Automatic deletion of settled container groups through the guardian
        # (``salad_settled_cleanup``); the operator's ``salad_settled_group_cleanup``.
        self.settled_group_cleanup = settled_group_cleanup is True
        # The executor's ``max_concurrent_paid_routes`` as the operator records it for control
        # (``salad_max_concurrent_routes``). When set, no more Salad grants exist at once than
        # routes can run, so a wide campaign waits before any grant or lease instead of after.
        self.route_width = route_width
        self.profiles = profiles
        self.credential_directory = credential_directory
        # Reads the image's total compressed layer size from its registry manifest. None until
        # the operator wires one; the receipt then records ``size_unavailable``. The runner waits
        # at most ``image_provenance.SIZE_READ_TIMEOUT_SECONDS`` for it and then records
        # ``size_unavailable``; a reader that calls a registry should also set its own timeout.
        self.manifest_size_reader = manifest_size_reader
        # Control's own read of the guardian's per-frame record (ADR 0041); None means no
        # Salad frame can settle on a guardian verdict.
        self.guardian_reader = guardian_reader

    def image_pull_size_bytes(self, stage: Any) -> int | None:
        """Total compressed layer bytes of the stage image, or None when not readable."""
        if self.manifest_size_reader is None:
            return None
        return self.manifest_size_reader(stage.image)

    # -- credential expiry (metadata only; never a value) -------------------------------

    def credential_state(self, profile: Any, now: float | None = None) -> dict[str, Any]:
        """Expiry state of the profile's pinned management credential. Never raises."""
        import time

        from . import credential_health
        from .salad_secret_files import PrivateFileSecretResolver

        when = time.time() if now is None else now
        metadata = None
        # Names only the class of cause, never a path or a value.
        reason = "no credential directory is configured for this service"
        if self.credential_directory:
            reason = "the credential store could not be read by this service"
            resolver = None
            try:
                resolver = PrivateFileSecretResolver(self.credential_directory)
                metadata = resolver.read_metadata(profile.credential_reference)
            except FileNotFoundError:
                metadata = None
                reason = "the credential directory or file does not exist"
            except PermissionError:
                metadata = None
                reason = "permission denied reading the credential store"
            except Exception:  # noqa: BLE001 - unreadable store is "unknown", not a crash
                metadata = None
            finally:
                if resolver is not None:
                    resolver.close()
        state = credential_health.evaluate(
            metadata, when, pinned_version=profile.credential_version
        )
        if metadata is None:
            state["reason"] = reason
        return {
            "provider_id": PROVIDER_ID,
            "profile": profile.name,
            "reference": profile.credential_reference,
            **state,
        }

    def _profile_of(self, stage: Any) -> Any:
        config = _salad_config(stage)
        if config is None or self.profiles is None:
            return None
        return self.profiles.get(config.profile)

    def image_pull_limits(self, stage: Any) -> tuple[int | None, bool]:
        """The stage's profile ceiling on the image's compressed pull size (default 4 GiB)."""
        profile = self._profile_of(stage)
        if profile is None:
            return self.descriptor.max_image_pull_bytes, False
        return profile.max_image_pull_bytes, profile.strict_image_pull

    def image_pull_bytes(self, stage: Any) -> int | None:
        """The operator-recorded pull size of the stage image's digest, if any."""
        profile = self._profile_of(stage)
        image = getattr(stage, "image", None)
        if profile is None or not isinstance(image, str) or "@" not in image:
            return None
        return profile.image_pull_sizes.get(image.split("@", 1)[1])

    def credential_health(self, now: float | None = None) -> list[dict[str, Any]]:
        profiles = self.profiles.profiles if self.profiles is not None else []
        return [self.credential_state(profile, now) for profile in profiles]

    def reconcile_closed_no_output(
        self, rt: RunnerServices, ctx: Any, attempt: Mapping[str, Any], settlement: int, basis: str
    ) -> bool:
        """ADR 0212: the driver's guardian-evidenced reconcile of a reconciled-without-output
        attempt (``SaladStageDriver.reconcile_closed_no_output``); False for the ordinary step."""
        return self.driver(rt).reconcile_closed_no_output(ctx, dict(attempt), settlement, basis)

    def driver(self, rt: RunnerServices) -> SaladStageDriver:
        """One driver per runner services object. It lives in the runner's own
        ``provider_state``, so it is evicted with the runner (a provider-held map would
        keep both alive: the driver references its runner)."""
        driver = rt.provider_state.get(PROVIDER_ID)
        if (
            driver is None
            or driver._profiles is not self.profiles
            or driver._guardian_reader is not self.guardian_reader
            or driver.charge_deadline_seconds != self.charge_deadline_seconds
        ):
            driver = rt.provider_state[PROVIDER_ID] = SaladStageDriver(
                rt,
                self.profiles,
                self.guardian_reader,
                charge_deadline_seconds=self.charge_deadline_seconds,
            )
        return driver

    # -- submit / approve -----------------------------------------------------------------

    def validate_stage(self, stage: Any) -> None:
        """Pure; ``salad`` fields iff the backend is Salad, and the workload contract
        owns argv, outputs and bytes. A stage with a non-public input may not declare
        fetch or redirect hosts (ADR 0040 §4); input classes are decided statically."""
        label = f"Stage {stage.key}"
        config = _salad_config(stage)
        if config is None:
            raise ValueError(f"{label}: salad is required for, and only for, {SALAD_BACKEND}")
        workload = config.workload
        if getattr(stage, "env", None) is not None:
            raise ValueError(f"{label}: env comes from the workload contract, not the stage")
        if getattr(stage, "egress", None) is not None:
            raise ValueError(f"{label}: the workload contract declares provider-wide egress")
        if not stage.inputs:
            raise ValueError(f"{label}: a Salad stage needs at least one input")
        if getattr(stage, "scratch_bytes", None) is not None:
            # Salad grants no scratch request (ADR 0059): its disk is the profile's. Refused
            # rather than ignored, so a placed stage never runs without the scratch it asked for.
            raise ValueError(f"{label}: scratch_bytes is not granted by Salad")
        if stage.retry.transient_exit_codes:
            raise ValueError(f"{label}: Salad stages have no exit code to classify as transient")
        if stage.max_exposure_cents < 1:
            raise ValueError(f"{label}: a Salad stage needs max_exposure_cents >= 1")
        # The pins first (ADR 0097): a fetch row that is not a pin is refused with its closed
        # reason, adapted or not.
        refusal = public_artifact_refusal(stage, config)
        if refusal is not None:
            raise ValueError(f"{label}: {refusal}")
        if config.adapted:
            self._validate_adapted(label, stage, config)
        elif list(stage.argv) != [SALAD_COMMAND, *workload.argv_template]:
            raise ValueError(f"{label}: argv must equal the workload contract's argv")
        if sorted(stage.output_paths) != sorted(o.name for o in workload.outputs):
            raise ValueError(f"{label}: output_paths must equal the contract's declared outputs")
        if stage.max_output_bytes < workload.output_bytes:
            raise ValueError(f"{label}: max_output_bytes is below the contract's output bytes")
        if stage.max_duration_seconds < workload.workload_seconds:
            raise ValueError(
                f"{label}: max_duration_seconds is below the contract's workload_seconds"
            )
        if not workload.outputs_supported():
            raise ValueError(f"{label}: declared outputs exceed the custody total")
        # The Kubernetes-job package refuses longer plans or argv; the lease also ends at
        # this duration, so it bounds the time humans have to resolve the attempt's reviews.
        if stage.max_duration_seconds > 3600:
            raise ValueError(f"{label}: max_duration_seconds <= 3600 and at most 32 argv items")
        # ADR 0290: the package's bound is on the task argv ``execution_spec`` builds, which for
        # an adapted stage is the command plus the contract's template (not the stage's argv).
        planned = 1 + len(workload.argv_template) if config.adapted else len(stage.argv)
        if planned > MAX_KUBERNETES_ARGV_ITEMS:
            raise ValueError(
                f"{label}: the task argv would have {planned} items (the Salad command plus "
                f"{planned - 1} workload argv_template tokens); the Kubernetes-job package "
                f"allows at most {MAX_KUBERNETES_ARGV_ITEMS}, so argv_template may have at most "
                f"{MAX_KUBERNETES_ARGV_ITEMS - 1} tokens"
            )
        if (
            public_pins(stage) is None
            and stage_has_nonpublic_input(stage)
            and _hosts_declared(config)
        ):
            raise ValueError(
                f"{label}: a stage with non-public input cannot declare workload fetch or "
                "redirect hosts"
            )

    @staticmethod
    def _validate_adapted(label: str, stage: Any, config: SaladStageSpec) -> None:
        """ADR 0076: the contract is the gpu_runtime_v1 launcher carrying this stage's argv.

        The stage's argv is the local-docker form; what runs on Salad is the contract's argv, whose
        manifest holds exactly the image entry with the stage's argv, so a person reviews one
        and the other cannot differ. Beside it the manifest holds exactly one ``file`` item per
        ``public_artifact`` pin of the stage (ADR 0097), and the contract's fetch rows and redirect
        hosts are exactly the pins: no other fetch, redirect host or env is declared. It may be a
        GPU candidate (ADR 0141 amendment 2026-11-23): ``check_stage`` still requires a GPU profile
        for it and a CPU-only one otherwise."""
        from .campaign_salad_adapter import adapted_manifest, public_file_items

        workload = config.workload
        try:
            if workload.runtime != GPU_RUNTIME_V1:
                raise ValueError("the workload must use the gpu_runtime_v1 layout")
            manifest = check_gpu_runtime_inline_rules(workload)
            items = None if manifest is None else manifest["fetches"]
            if not items or not is_image_item(items[0]) or items[0]["argv"] != list(stage.argv):
                raise ValueError("the manifest must be the stage's argv as its one image entry")
            files, hosts = public_file_items(stage)
            # ADR 0278: the checkpoint interval is in the manifest exactly when the stage sets it.
            every = getattr(stage, "checkpoint_every_seconds", None)
            if manifest != adapted_manifest(list(stage.argv), files, hosts, every):
                raise ValueError(
                    "the manifest must be the image entry plus exactly the stage's pinned files"
                )
            rows = sorted((f.url, f.sha256, f.max_bytes) for f in workload.egress.fetches)
            pinned = sorted((f["url"], f["sha256"], f["max_bytes"]) for f in files)
            if rows != pinned or list(workload.egress.redirect_hosts) != hosts or workload.env:
                raise ValueError(
                    "an adapted workload declares no fetch or redirect host beyond the stage's "
                    "pins, and no env"
                )
        except ValueError as error:
            raise ValueError(f"{label}: adapted stage: {error}") from None

    def check_adapted_input(
        self, connection: sqlite3.Connection, stage: Any, entries: Any, upstream: Any
    ) -> None:
        """An adapted stage's reviewed contract still declares the input the stage now has.

        A re-run (ADR 0069/0209) or a retry spec carries the expanded adapted ``provider_config``
        over changed inputs, so the contract's declared input is checked here, at submit and at
        approval, against a fresh ``input_plan``: the same snapshot digest (or the late-bind /
        re-run key the stage rebinds to) and a cap that covers the plan's. A mismatch is a 409
        before any hold, never a stage that cannot route. Stages that are not adapted are
        unchanged (their contract is reviewed as written)."""
        config = _salad_config(stage)
        if config is None or not config.adapted:
            return
        profile = None if self.profiles is None else self.profiles.get(config.profile)
        if profile is None or getattr(profile, "stage_adapter", None) is None:
            return  # check_stage refuses an unknown profile; no adapter section: nothing to plan
        plan = input_plan(stage, profile, entries, upstream)
        declared = config.workload.input
        problem = None
        if plan is None or declared is None:
            if (plan is None) != (declared is None):
                problem = "the workload contract's input does not match the stage's inputs"
        elif declared.snapshot_digest not in {plan[0], rebound_key(stage)}:
            problem = "the workload contract declares an input other than the stage's inputs"
        elif declared.max_bytes < plan[1]:
            problem = "the workload contract's input cap is below the stage's inputs"
        if problem is not None:
            raise Conflict(
                f"Stage {stage.key!r}: adapted Salad contract is stale: {problem}; "
                "re-derive it from the current inputs."
            )

    def runtime_capabilities(self, stage: Any) -> frozenset[str] | None:
        """What the stage's runtime image can do, from the operator profile's
        ``image_capabilities`` for that allowlisted digest (metadata only). None, unknown, when
        Salad is not enabled, the profile is unknown or the operator declared nothing for the
        image: placement then refuses a pinned-fetch stage here (fail closed)."""
        profiles = self.profiles
        config = _salad_config(stage)
        if profiles is None or config is None:
            return None
        profile = profiles.get(config.profile)
        return None if profile is None else profile.image_runtime_capabilities(stage.image)

    def _check_credential(self, profile: Any) -> None:
        """Refuse up front when the profile's credential is expired, revoked or pinned at a
        version that is not the enrolled one (metadata only; unknown or warning never refuses)."""
        state_of = getattr(self, "credential_state", None)
        state = state_of(profile) if state_of is not None else None
        if credential_blocked(state):
            raise CredentialBlocked(credential_message(state), state)

    def check_stage(self, connection: sqlite3.Connection, project_id: str, stage: Any) -> None:
        """Operator profile ceilings for one Salad stage; every refusal is a 409.

        Input admission (data class and trust) is the core's ``check_stage_inputs``; it is
        provider-level (the Salad provider's trust setting and the stage's worker), so it holds
        for every profile of the stage alike.

        ADR 0151: each of the stage's ``alternate_profiles`` passes exactly the checks of its
        own profile (registered, this organization and project, the stage's worker, GPU/CPU
        kind, credential, image allowlist, per-run and per-task ceilings, CPU worst case) with
        the stage's unchanged ``max_exposure_cents``; a refusal names the alternate."""
        profiles = self.profiles
        if profiles is None or not profiles.profiles:
            raise Conflict(SALAD_REFUSAL)
        config = _salad_config(stage)
        self._check_profile(connection, project_id, stage, config, config.profile)
        order = profile_order(config)
        _check_fallbacks_reach_profiles(stage, order)
        for name in order[1:]:
            try:
                self._check_profile(connection, project_id, stage, config, name)
            except CredentialBlocked:
                raise  # its message already names the profile
            except Conflict as error:
                raise Conflict(f"Salad stage alternate profile {name!r}: {error}") from None

    def _check_profile(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        stage: Any,
        config: SaladStageSpec,
        name: str,
    ) -> None:
        """``check_stage`` for one listed profile of the stage."""
        profile = self.profiles.get(name)
        if profile is None:
            raise Conflict("Salad stage names an unknown operator profile.")
        project = connection.execute(
            "SELECT org_id FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if (
            project is None
            or profile.org_id != project["org_id"]
            or profile.project_id != project_id
        ):
            raise Conflict("Salad profile does not belong to this organization and project.")
        if config.worker_principal_id != profile.worker_principal_id:
            raise Conflict("Salad stage worker is not the profile's worker.")
        # Placement (ADR 0062): a stage that declares no GPU runs only on a CPU-only profile,
        # and a GPU stage never on one, so neither wastes a GPU nor fails at the provider.
        if config.gpu != profile.gpu:
            raise Conflict(
                "Salad stage needs a GPU profile."
                if config.gpu
                else "Salad stage declares no GPU and needs a CPU-only profile."
            )
        self._check_worker(connection, project["org_id"], project_id, config.worker_principal_id)
        self._check_credential(profile)
        # The route window must cover provisioning plus the declared run; never shortened.
        refusal = salad_route_window_refusal(
            config.workload.workload_seconds,
            profile.route_max_seconds,
            f"profile {profile.name!r} route_max_seconds",
        )
        if refusal is not None:
            raise Conflict(f"Salad stage refused: {refusal}.")
        # Every lease is capped by the grant lifetime: one shorter than what a lease must cover
        # could only stop the stage after any wait (ADR 0207 amendment).
        refusal = lease_cap_admission_refusal(
            config.grant_ttl_seconds, stage.max_duration_seconds, profile.route_max_seconds
        )
        if refusal is not None:
            raise Conflict(f"Salad stage refused: {refusal}.")
        # A profile that requires it: the stage's declared vCPU count is the container's own.
        refusal = vcpu_declaration_refusal(profile, config.workload)
        if refusal is not None:
            raise Conflict(f"Salad stage refused: {refusal}.")
        refusal = public_artifact_refusal(stage, config)
        if refusal is not None:
            raise Conflict(f"Salad stage refused: {refusal}.")
        if (
            public_pins(stage) is None
            and _hosts_declared(config)
            and admitted_nonpublic_input(connection, stage)
        ):
            raise Conflict(
                "Salad stage input is not public (or carries approved code) and cannot "
                "declare workload fetch or redirect hosts."
            )
        if not profile.image_allowed(stage.image):
            raise Conflict(
                "Salad stage image digest is not allowlisted by the operator profile: add "
                f'"sha256:{stage.image.split("@sha256:", 1)[-1]}" to allowed_image_digests of '
                f"profile {profile.name!r}."
            )
        refusal = cpu_quota_image_refusal(profile, stage.image)
        if refusal is not None:
            raise Conflict(f"Salad stage refused: {refusal}.")
        if stage.max_exposure_cents > profile.max_run_cents:
            raise Conflict("Salad stage exposure exceeds the profile's per-run ceiling.")
        if not profile.gpu:
            # A CPU profile has static operator rates, so the worst-case cost of the stage's
            # whole duration is known now; the per-run cap is enforced at admission, not only
            # by the guardian while it runs.
            worst = profile.estimated_cents(stage.max_duration_seconds)
            if worst > stage.max_exposure_cents:
                raise Conflict(
                    "Salad stage's estimated CPU cost for its full duration exceeds its "
                    "max_exposure_cents."
                )
        # Every attempt holds its own exposure, an enabled infrastructure retry (ADR 0058), a
        # pre-custody reallocation retry (ADR 0179) or class fallback (ADR 0060 addendum)
        # included: the per-task ceiling counts them all.
        attempts = stage.retry.hold_attempts
        if stage.max_exposure_cents * attempts > profile.max_task_cents:
            raise Conflict("Salad stage worst-case hold exceeds the profile's per-task ceiling.")

    @staticmethod
    def _check_worker(
        connection: sqlite3.Connection, org_id: str, project_id: str, worker_id: str
    ) -> None:
        from .store import Forbidden

        try:
            worker = Store._live_principal(
                connection, {"id": worker_id, "org_id": org_id}, audience="worker"
            )
        except Forbidden:
            raise Conflict("Campaign worker is not registered.") from None
        if (
            worker["kind"] != "worker"
            or worker["role"] != "agent"
            or worker["project_id"] != project_id
        ):
            raise Conflict("Campaign worker is not authorized for this project.")

    def execution_spec(self, stage: Any, input_digest: str) -> dict[str, Any]:
        """The task plan's execution spec: the base plan contract only, because the
        workload contract declares Salad's provider-wide egress."""
        config = _salad_config(stage)
        argv = list(stage.argv)
        if config is not None and config.adapted:
            workload = config.workload
            if is_late_bound(stage, workload):
                # The stage-output inputs are composed now: the plan carries the bound argv,
                # the same one the route's contract carries (``bind_workload``).
                workload = bind_workload(workload, input_digest)
            argv = [SALAD_COMMAND, *workload.argv_template]
        return ExecutionSpec(
            argv=argv,
            input_snapshot_digest=input_digest,
            pinned_skill_digests=[],
            output_paths=list(stage.output_paths),
            profile="kubernetes-opencode",
            network_enabled=False,
            max_output_bytes=stage.max_output_bytes,
        ).model_dump(mode="json")

    # -- submit -----------------------------------------------------------------------------

    def prepare(self, rt: RunnerServices, ctx: Any, key: str) -> PrepareResult:
        return self.driver(rt).scaffold(ctx, key)  # type: ignore[return-value]

    def grant_request(self, rt: RunnerServices, ctx: Any, stage: Any) -> GrantRequest:
        config = _salad_config(stage)
        approval = getattr(ctx, "approval", None)
        return GrantRequest(
            worker_principal_id=config.worker_principal_id,
            ttl_seconds=config.grant_ttl_seconds,
            expires_not_after=approval["expires_at"] if approval else None,
        )

    def after_admit(self, rt: RunnerServices, ctx: Any, attempt: Mapping[str, Any]) -> None:
        self.driver(rt).admitted(attempt["id"])

    # -- poll -------------------------------------------------------------------------------

    def experiment_ready(
        self, rt: RunnerServices, ctx: Any, stage_row: Mapping, stage: Any
    ) -> bool:
        """Study variant and split lock for the stage experiment; False after a step ran."""
        return self.driver(rt).experiment_ready(ctx, dict(stage_row), stage)

    def retry_input_refusal(
        self, rt: RunnerServices, ctx: Any, stage_row: Mapping, stage: Any
    ) -> str | None:
        """A closed reason when a checkpoint retry's raised input cap does not fit the operator
        profile (ADR 0211); the runner fails the stage with it before any lease or hold."""
        return self.driver(rt).retry_input_refusal(ctx, dict(stage_row), stage)

    def advance(self, rt: RunnerServices, ctx: Any, stage_row: Mapping, attempt: Mapping) -> bool:
        driver = self.driver(rt)
        spec_stage = driver._spec(ctx, stage_row["stage_key"])
        return self._translate(
            lambda: driver.advance(ctx, dict(stage_row), spec_stage, dict(attempt))
        )

    def observe(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Observation:
        """A Salad attempt has no exit code; its verdict is the recorded evidence verdict."""
        verdict = attempt.get("salad_verdict")
        evidence = attempt.get("salad_evidence_digest")
        if verdict == "ok":
            return Observation(
                "succeeded",
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if verdict is None:
            return Observation("running")
        start_failure = self._guardian_record(rt, attempt, "start_failure")
        if type(start_failure) is dict and type(start_failure.get("machines")) is int:
            # ADR 0193 (amended): the guardian saw the container fail to start on several
            # distinct machines before any custody began. The image or its command is at fault,
            # so another machine, another class or another attempt of the same digest would
            # fail the same way: permanent, and never a class-fallback trigger (the fallback
            # reads only ``prestart_failure`` and the allocation timeout, neither of which this
            # carries).
            codes = (self._guardian_record(rt, attempt, "start_events") or {}).get("exit_codes")
            exit_text = (
                f", exit_code={codes[0]}"
                if type(codes) is list and codes and type(codes[0]) is int
                else ""
            )
            events = self._guardian_record(rt, attempt, "start_events") or {}
            if "instance_exited" not in (events.get("events") or []):
                # Salad also moves a healthy instance between nodes while it allocates, pulls
                # or creates, so three machines alone do not prove the start failed. Without a
                # recorded ``instance_exited`` (no read, an empty or rate-limited one) the
                # attempt is not a permanent failure of the digest: a fresh attempt may retry,
                # bounded by ``retry.max_reallocation_retries``.
                return Observation(
                    "failed_transient",
                    failure_class=REALLOCATED_PRECUSTODY,
                    detail=(
                        f"{REALLOCATED_PRECUSTODY}: start_failure_suspected_unconfirmed: "
                        f"{start_failure['machines']} distinct machines, no recorded "
                        "instance_exited"
                    )[:500],
                    evidence_kind="salad_live_receipt",
                    evidence_digest=evidence,
                    manifest_id=attempt.get("manifest_id"),
                )
            return Observation(
                "failed_permanent",
                failure_class="start_failure_suspected",
                detail=(
                    "start_failure_suspected: the container failed to start on "
                    f"{start_failure['machines']} distinct machines before its first call-in"
                    f"{exit_text}"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        timeout = self._allocation_timeout(rt, attempt)
        # Only the guardian's own recorded timeout counts. A reason string the executor
        # reported (the live receipt's detail) is not evidence of a placement failure.
        if timeout is not None:
            # The guardian cancelled the group because nothing was ever allocated: a placement
            # failure (the runner bounds and reroutes it like an infrastructure one), never the
            # stage's own logic failing.
            return Observation(
                "failed_transient",
                failure_class="infra_allocation_timeout",
                detail=(
                    "allocation_timeout: no instance allocated within the allocation deadline"
                    if timeout["deadline_seconds"] is None
                    else f"allocation_timeout: no instance allocated within "
                    f"{timeout['deadline_seconds']}s (elapsed {timeout['elapsed_seconds']}s)"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if self._guardian_never_allocated(rt, attempt):
            # ADR 0225: the guardian's closed frame says no machine was ever placed, seen running
            # or served by custody, and the route ended at its limit or by the provider's own
            # stop. Nothing ran: provider capacity, retried within ``retry.infra_retries``.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_NEVER_ALLOCATED,
                detail=(
                    f"{INFRA_SALAD_NEVER_ALLOCATED}: the route ended before any machine was "
                    "allocated or seen running; nothing ran"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        exited = exit_failure_detail(self._guardian_record(rt, attempt, "start_events"))
        # One read of the recorded final and receipt serves every rule below (the exit rules,
        # the identity rule and the silent/no-work rules).
        recorded_final, recorded_receipt = self._final_and_receipt(rt, attempt)
        final, receipt = (None, None) if exited is None else (recorded_final, recorded_receipt)
        # ADR 0315: an identity-token failure before custody is a startup failure whichever
        # stop cause reached the guardian first, and whether or not its events read named the
        # exit. The guardian-side rules (ADR 0227, ADR 0293) still decide first when they apply.
        identity = (
            None
            if exited is not None
            and (
                _runtime_exit_on_read_failures(final) is not None
                or _runtime_exit_after_safety_stop(final) is not None
                or _runtime_exit_on_late_guardian(final, receipt) is not None
            )
            else _identity_timeout_before_custody(recorded_final, recorded_receipt)
        )
        if identity is not None:
            # Same class, pool, backoff and settlement as ADR 0300's exit before custody.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_EXIT_BEFORE_CUSTODY,
                detail=identity,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        read_failed = None if exited is None else _runtime_exit_on_read_failures(final)
        stopped_first = None if exited is None else _runtime_exit_after_safety_stop(final)
        late = None if exited is None else _runtime_exit_on_late_guardian(final, receipt)
        early = (
            None
            if exited is None
            or read_failed is not None
            or stopped_first is not None
            or late is not None
            else _exit_before_custody(final, receipt)
        )
        if early is not None:
            # ADR 0300: an exit 1 before any custody work, on the guardian's own record, is one
            # failure whichever stop cause the guardian saw first: a startup failure retried from
            # the stage's startup pool with backoff (never ``retry.infra_retries``). Settlement
            # is unchanged (the bounded hold or the recorded charge); no output is accepted.
            # A guardian-side cause (its own failed reads, its safety stop, or its late answer
            # to this frame's custody call, ADR 0293) explains the exit more specifically and
            # keeps its own class and ``retry.infra_retries`` (ADR 0300 precedence note).
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_EXIT_BEFORE_CUSTODY,
                detail=early,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        moved = None if exited is None else _runtime_exit_on_moved_frame(final, receipt)
        if moved is not None:
            # A provider move broke the run's custody calls, not the stage's own code: the
            # guardian's own final shows the move, and either the run never began custody,
            # the GPU runtime's status line names a custody/input refusal (never ``entry``), or
            # the tail could not be read at all (ADR 0264: a crash is infrastructure unless a
            # record positively names the stage's code).
            # Infrastructure, retried within ``retry.infra_retries`` and settled like any
            # provider-moved attempt (``_runtime_exit_on_moved_frame``).
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_REALLOCATED,
                detail=moved,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if stopped_first is not None:
            # ADR 0227 item 3: the safety plane stopped the run for its own health first; the
            # runtime's refused custody call after that stop is not the stage's failure. Same
            # class, retry bound and settlement (the whole hold) as any safety stop.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_SAFETY_STOP,
                detail=stopped_first,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if read_failed is not None:
            # ADR 0227: no move, but the guardian refused the run's input or custody calls on
            # its own failed provider reads, and the runtime failed at exactly such a call (never
            # ``entry``). Infrastructure, retried within ``retry.infra_retries``; settlement is
            # unchanged (the whole bounded hold on a clean final).
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_PROVIDER_READ_FAILED,
                detail=read_failed,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if late is not None:
            # ADR 0293: the guardian's own record says it answered this frame's last custody
            # call late, shortly before the exit; the runtime failed at a custody call (never
            # ``entry``) and no output was kept.
            # Infrastructure, retried within ``retry.infra_retries``; settlement is unchanged.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_GUARDIAN_LATE,
                detail=late,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        claim = None if exited is None else _runtime_exit_at_claim(final, receipt)
        if claim is not None:
            # ADR 0335: the runtime exited at its begin-once claim, before the stage could run,
            # after the guardian refused a workload call; nothing past the claim was recorded.
            # Custody-channel infrastructure, retried within ``retry.infra_retries``; settlement
            # is unchanged. Every rule above is more specific and decides first.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_CUSTODY_UNAVAILABLE,
                detail=claim,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if exited is not None:
            # The recorded system events name a non-zero process exit (not a kill or a platform
            # stop): the workload's own entry failure. A replacement machine would fail the same
            # way, so this is permanent, never ``salad_interrupted`` (which spends an infra
            # retry) or a pre-custody reallocation, whatever stop cause the guardian recorded.
            # Checked before the route-deadline records (q-2711 x ADR 0206): a run that exited
            # non-zero and also reached its route limit is never a provisioning-overrun retry.
            return Observation(
                "failed_permanent",
                failure_class=EXIT_FAILURE_CLASS,
                detail=exited,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        silent_final, silent_receipt = recorded_final, recorded_receipt
        silent = start_silent_record(silent_final)
        if silent is not None and receipt_nothing_ran(silent_receipt):
            # ADR 0299: the guardian stopped an assigned container that made no custody call
            # within its first-call deadline; the stage's code cannot run before that call.
            # Infrastructure, retried within ``retry.infra_retries``; settled as any failed
            # attempt. Custody unknown, an output or an exit code keeps today's class.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_START_SILENT,
                detail=(
                    f"{INFRA_SALAD_START_SILENT}: a machine was assigned but the run made no "
                    f"custody call within {silent['deadline_seconds']}s "
                    f"(elapsed {silent['elapsed_seconds']}s)"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        deadline = self._route_deadline(rt, attempt)
        if provisioning_overrun(deadline):
            # The machine was placed but the workload never got going before the route limit
            # (no custody work, at most a minute seen running): a slow pull or start, retried
            # as infrastructure, never the stage's own failure.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_PROVISIONING_OVERRUN,
                detail=(
                    f"{INFRA_SALAD_PROVISIONING_OVERRUN}: the route deadline came after "
                    f"{deadline['running_seconds']}s running with no custody work begun"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if cost_cap_before_first_call(silent_final, silent_receipt):
            # ADR 0303: the guardian's budget stop on a run whose records positively show no
            # custody work, no output and no exit: a slow start ate the hold (accrual counts
            # running time from the first sighting). Classification only: settlement is
            # unchanged (no ``provisioning_overrun`` record, so no accrued-estimate settlement).
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_PROVISIONING_OVERRUN,
                detail=(
                    f"{INFRA_SALAD_PROVISIONING_OVERRUN}: the guardian's budget stop (cost_cap) "
                    "came before any custody work began, with no output and no exit; a slow "
                    "start, not an overspend"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        no_work = guardian_nothing_after_claim(silent_final, silent_receipt)
        stalled = silent_final.get("route_deadline") if type(silent_final) is dict else None
        if (
            stalled_before_first_call(stalled)
            and silent_final.get("stop_cause") in (None, "deadline")
            and silent_final.get("container_log") is None
            and receipt_nothing_ran(silent_receipt)
        ) or (not no_work and deadline_stop_before_first_call(silent_final, silent_receipt)):
            # ADR 0315: the guardian's status word in the receipt also counts when its
            # route-limit record lacks it (``deadline_stop_before_first_call``). An answered
            # events read with no exit (``no_work``) keeps ADR 0303's startup-pool class.
            # ADR 0299: the route or run limit stopped a placed machine whose workload never
            # made its first custody call (guardian and receipt both say so positively, no
            # output, no exit): the same placement failure, from an old guardian or a limit
            # shorter than the first-call deadline. Classification only: settlement keeps the
            # narrow ``provisioning_overrun`` record.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_PROVISIONING_OVERRUN,
                detail=(
                    f"{INFRA_SALAD_PROVISIONING_OVERRUN}: the {stalled['limit']} limit came "
                    f"after {stalled['running_seconds']}s running with no custody call ever made"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if self._guardian_unavailable_prestart(rt, attempt):
            # The guardian's IPC was down while the server minted or checked the input ticket,
            # before any start effect: an outage, not the stage's logic. Retried as
            # infrastructure within ``retry.infra_retries``.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_GUARDIAN_UNAVAILABLE,
                detail=(
                    f"{INFRA_SALAD_GUARDIAN_UNAVAILABLE}: the guardian was unavailable before "
                    "the group was started"
                ),
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if self._provider_read_unavailable_prestart(rt, attempt):
            # ADR 0288: the fresh provider preflight failed after its retry budget (429, 5xx,
            # timeout or connection failure) before any create or start was sent: retried as
            # infrastructure within ``retry.infra_retries``.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_PROVIDER_READ_UNAVAILABLE,
                detail=(
                    f"{INFRA_SALAD_PROVIDER_READ_UNAVAILABLE}: the provider preflight was "
                    "unavailable before anything was sent"
                ),
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if deadline is not None and self._executor_lost(attempt):
            # ADR 0212 addendum: the executor died mid-route (route loss reported, no receipt),
            # so nothing collected the run and the guardian's route-deadline stop is the likely
            # shape of that death, not the stage's own failure. It ends as the lost-route class,
            # retried within ``retry.infra_retries``; a provisioning overrun keeps its class
            # (checked above). Outputs are never accepted.
            lost_detail = self._failure_detail(attempt)
            tail = (
                f"; the guardian stopped the group at the route deadline after "
                f"{deadline['running_seconds']}s running"
            )
            if tail not in lost_detail:  # a repeated observe gives the same detail
                lost_detail += tail
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_EXECUTOR_LOST,
                detail=f"salad:{lost_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if deadline is not None and no_work:
            return self._startup_no_work(attempt, evidence)
        if deadline is not None:
            # The guardian stopped a run after an instance was seen because the route window
            # ran out: not a workload bug, and not retried here (retry policy is separate).
            return Observation(
                "failed_permanent",
                failure_class="route_deadline_reached",
                detail=(
                    f"route_deadline_reached: stopped at the route deadline after "
                    f"{deadline['running_seconds']}s running"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        # The class is durable: before the runner records its observation the detail carries it;
        # afterwards the stored failure_class (and the ``salad:``-prefixed detail) do, so a
        # repeated observe of the same attempt gives the same answer.
        failure_detail = self._failure_detail(attempt)
        stored_class = attempt.get("failure_class")
        if stored_class == REALLOCATED_PRECUSTODY or failure_detail.startswith(
            REALLOCATED_PRECUSTODY
        ):
            # ADR 0179: moved by the provider before any custody work; a fresh attempt may retry.
            return Observation(
                "failed_transient",
                failure_class=REALLOCATED_PRECUSTODY,
                detail=f"salad:{failure_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if stored_class == SALAD_INTERRUPTED or failure_detail.startswith(SALAD_INTERRUPTED):
            # Moved after custody began, stop confirmed by the provider's own read: a fresh
            # attempt (new operation, own claim and hold) may retry within ``infra_retries``.
            return Observation(
                "failed_transient",
                failure_class=SALAD_INTERRUPTED,
                detail=f"salad:{failure_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if stored_class == INFRA_SALAD_REALLOCATED or failure_detail.startswith(
            INFRA_SALAD_REALLOCATED
        ):
            # The provider moved the instance (route flag, provider read and exited worker all
            # confirmed) without the guardian's custody word: infrastructure, retried within
            # ``retry.infra_retries`` by the runner.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_REALLOCATED,
                detail=f"salad:{failure_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if stored_class == INFRA_SALAD_RECONCILED_NO_OUTPUT or failure_detail.startswith(
            INFRA_SALAD_RECONCILED_NO_OUTPUT
        ):
            # ADR 0212: the route never confirmed termination, but the guardian's recorded final
            # is the safety service's provider-confirmed close of an uncertain allocation and no
            # output was retained (control's verify step checked every condition). Outputs are
            # never accepted; retried within ``retry.infra_retries`` by the runner.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_RECONCILED_NO_OUTPUT,
                detail=f"salad:{failure_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if self._executor_lost(attempt):
            # ADR 0212 addendum: the live check is gone with no receipt and the guardian's own
            # final is terminal with no output kept (control's driver checked every condition).
            # Outputs are never accepted; retried within ``retry.infra_retries`` by the runner.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_EXECUTOR_LOST,
                detail=f"salad:{failure_detail}"[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if self._guardian_record(rt, attempt, "retained_before_move") is True:
            # The run retained its output first; then the provider changed the allocation while
            # the group was stopping, so the guardian could only close the frame by the
            # provider-confirmed reconcile and never sealed custody (it cannot confirm a writer
            # died after a move). The outputs are not accepted; the provider's own move is
            # infrastructure, retried within ``retry.infra_retries``. Selected only by the
            # guardian's recorded final, never by the receipt's reason.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_REALLOCATED,
                detail=(
                    f"{INFRA_SALAD_REALLOCATED}: the allocation changed while the group was "
                    "stopping after its output was retained; the provider confirmed the exact "
                    "group stopped; custody unsealed, outputs not accepted"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        safety_cause = self._guardian_record(rt, attempt, "safety_stop_cause")
        if safety_cause in SAFETY_STOP_CAUSES:
            # The safety plane stopped the route for its own health (silence, a restart, an
            # unreadable provider or rate, an uncertain clock, a failed loop pass). Only the
            # guardian's first stop cause on the executor's recorded final selects this, never
            # a receipt reason: infrastructure, retried within ``retry.infra_retries``.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_SAFETY_STOP,
                detail=(
                    f"{INFRA_SALAD_SAFETY_STOP}: the Salad safety plane stopped the route "
                    f"({safety_cause}); not evidence about the stage"
                )[:500],
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        if no_work:
            return self._startup_no_work(attempt, evidence)
        reported = _reported_custody_failure(silent_final, silent_receipt)
        if reported is not None:
            # ADR 0315: the runtime reported an input/custody failure (no exit, no output) and
            # the guardian's own final shows its side of the custody channel failed. Retried
            # within ``retry.infra_retries``; settlement is unchanged.
            return Observation(
                "failed_transient",
                failure_class=INFRA_SALAD_CUSTODY_UNAVAILABLE,
                detail=reported,
                evidence_kind="salad_live_receipt",
                evidence_digest=evidence,
                manifest_id=attempt.get("manifest_id"),
            )
        detail = f"salad:{failure_detail or 'not_passed'}"[:500]
        # A class already recorded is kept: the guardian's record may be refreshed after it.
        not_passed = (
            stored_class
            if stored_class in SALAD_NOT_PASSED_CLASSES
            else not_passed_class(silent_final, silent_receipt)
        )
        return Observation(
            "failed_permanent",
            failure_class=not_passed,
            detail=detail,
            evidence_kind="salad_live_receipt",
            evidence_digest=evidence,
            manifest_id=attempt.get("manifest_id"),
        )

    @staticmethod
    def _startup_no_work(attempt: Mapping[str, Any], evidence: Any) -> Observation:
        """ADR 0303 (M3 part 1): the guardian's closed record positively shows nothing ran after
        the claim (``guardian_nothing_after_claim``: no custody work, no output, no exit), so the
        attempt never ends in a permanent class; it spends the stage's startup pool with the
        startup backoff. Only the two permanent fall-throughs (``route_deadline_reached`` and
        the not-passed classes) reach it; every narrower class above keeps its own. Settlement is
        unchanged; no output is accepted."""
        return Observation(
            "failed_transient",
            failure_class=INFRA_SALAD_STARTUP_NO_WORK,
            detail=(
                f"{INFRA_SALAD_STARTUP_NO_WORK}: the guardian's record shows no custody work, no "
                "output and no exit after the claim; nothing of the stage ran"
            ),
            evidence_kind="salad_live_receipt",
            evidence_digest=evidence,
            manifest_id=attempt.get("manifest_id"),
        )

    def _guardian_unavailable_prestart(
        self, rt: RunnerServices, attempt: Mapping[str, Any]
    ) -> bool:
        """True only for a failed receipt that proves no start was dispatched (``_prestart_record``)
        and whose pre-start failure is a ticket mint or input delivery check that raised
        ``GuardianUnavailable``. Anything else, unreadable or older is False."""
        if rt is None or attempt.get("id") is None or attempt.get("campaign_id") is None:
            return False
        try:
            receipt = self._prestart_record(rt._one, attempt)
        except Exception:  # noqa: BLE001 - unreadable evidence is not proof
            return False
        record = None if receipt is None else receipt.get("prestart_failure")
        return (
            type(record) is dict
            and record.get("class") in GUARDIAN_UNAVAILABLE_PRESTART_CLASSES
            and record.get("exception") == "GuardianUnavailable"
            and receipt.get("create_rejection") is None
        )

    def _provider_read_unavailable_prestart(
        self, rt: RunnerServices, attempt: Mapping[str, Any]
    ) -> bool:
        """True only for a failed receipt that proves no start was dispatched (``_prestart_record``)
        and whose pre-start failure is a retryable provider-read outage
        (``provider_read_retryable``). Anything else, unreadable or older is False."""
        if rt is None or attempt.get("id") is None or attempt.get("campaign_id") is None:
            return False
        try:
            receipt = self._prestart_record(rt._one, attempt)
        except Exception:  # noqa: BLE001 - unreadable evidence is not proof
            return False
        return (
            receipt is not None
            and receipt.get("create_rejection") is None
            and provider_read_retryable(receipt.get("prestart_failure"))
        )

    @staticmethod
    def _failure_detail(attempt: Mapping[str, Any]) -> str:
        """The attempt's failure detail without the ``salad:`` prefix the runner stores."""
        return str(attempt.get("failure_detail") or "").removeprefix("salad:")

    @classmethod
    def _executor_lost(cls, attempt: Mapping[str, Any]) -> bool:
        """The attempt was resolved as a lost route (ADR 0212 addendum): its stored class, or
        before the runner records one, the detail the route-lost resolve wrote."""
        return attempt.get("failure_class") == INFRA_SALAD_EXECUTOR_LOST or cls._failure_detail(
            attempt
        ).startswith(INFRA_SALAD_EXECUTOR_LOST)

    @staticmethod
    def _route_deadline(rt: RunnerServices, attempt: Mapping[str, Any]) -> dict[str, Any] | None:
        """The guardian's recorded route-deadline cut after an instance was seen, or None."""
        if rt is None or attempt.get("id") is None:
            return None
        row = rt._one(
            "SELECT guardian_final_json FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        )
        if row is None or row["guardian_final_json"] is None:
            return None
        try:
            found = json.loads(row["guardian_final_json"]).get("route_deadline")
        except ValueError:
            return None
        if (
            type(found) is dict
            and type(found.get("running_seconds")) is int
            and found.get("limit") == "route_deadline"
        ):
            return found  # a declared-run cap overrun is the workload's, not the route's
        return None

    def _final_and_receipt(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> tuple[Any, Any]:
        """The executor's recorded guardian final and live receipt for this attempt (dicts), or
        None for each that is missing or unreadable; one row read."""
        row = None
        if rt is not None and attempt.get("id") is not None:
            row = rt._one(
                "SELECT guardian_final_json, live_receipt_json FROM campaign_salad_attempts "
                "WHERE attempt_id=?",
                (attempt["id"],),
            )
        if row is None:
            return None, None

        def parsed(name: str) -> Any:
            try:
                value = row[name]
                return json.loads(value) if value is not None else None
            except (IndexError, KeyError, TypeError, ValueError):
                return None

        return parsed("guardian_final_json"), parsed("live_receipt_json")

    @staticmethod
    def _guardian_record(rt: RunnerServices, attempt: Mapping[str, Any], key: str) -> Any:
        """One key of the executor's recorded guardian final for this attempt, or None."""
        if rt is None or attempt.get("id") is None:
            return None
        row = rt._one(
            "SELECT guardian_final_json FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        )
        if row is None or row["guardian_final_json"] is None:
            return None
        try:
            return json.loads(row["guardian_final_json"]).get(key)
        except (ValueError, AttributeError):
            return None

    @classmethod
    def _guardian_never_allocated(cls, rt: RunnerServices, attempt: Mapping[str, Any]) -> bool:
        """The recorded guardian final carries ``never_allocated`` and nothing contradicts it
        (``campaign_infra_retry.never_allocated_marked``, the predicate settlement reads too).
        Missing or unknown evidence is False (today's behaviour)."""
        if rt is None or attempt.get("id") is None:
            return False
        row = rt._one(
            "SELECT guardian_final_json FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        )
        if row is None or row["guardian_final_json"] is None:
            return False
        try:
            final = json.loads(row["guardian_final_json"])
        except ValueError:
            return False
        return never_allocated_marked(final)

    @staticmethod
    def _allocation_timeout(
        rt: RunnerServices, attempt: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """The guardian's recorded allocation timeout for this attempt, or None."""
        if rt is None or attempt.get("id") is None:
            return None  # nothing to look up: the verdict alone decides, as before
        row = rt._one(
            "SELECT guardian_final_json FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        )
        if row is None or row["guardian_final_json"] is None:
            return None
        try:
            found = json.loads(row["guardian_final_json"]).get("allocation_timeout")
        except ValueError:
            return None
        if (
            type(found) is dict
            and type(found.get("elapsed_seconds")) is int
            and type(found.get("deadline_seconds")) is int
        ):
            return found
        return None

    # -- cancel -----------------------------------------------------------------------------

    def cancel(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        return self._translate(lambda: self.driver(rt).unwind(ctx, key, dict(attempt)))

    def stop_unknown(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool:
        """ADR 0216: the reduce-only stop of a cancelled campaign's unknown attempt (its route
        cancelled); True while that step is still outstanding."""
        return self._translate(lambda: self.driver(rt).stop_unknown(ctx, key, dict(attempt)))

    # -- cost / settle ----------------------------------------------------------------------

    def settle(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Settlement:
        """Never zero without an unclaimed proof; waits for a charge otherwise.

        Basis values are ADR 0038's: ``unclaimed_zero``, ``human_reconcile``,
        ``human_charge`` and ``guardian_bounded_hold`` (provisional, so not final)."""
        row = dict(attempt)
        cents, basis = self._translate(lambda: self.driver(rt).settlement_for(None, row))
        return Settlement(cents=cents, basis=basis, final=basis != "guardian_bounded_hold")

    def free_slots(self, rt: RunnerServices, ctx: Any, stage: Any) -> int | None:
        """Route slots left, or None when the operator recorded no executor width (unbounded,
        as before). Counts every Salad attempt, of any campaign, that occupies a route slot
        (``ROUTE_SLOT_SQL``): it holds a grant, its status is not terminal, and its phase is
        between the grant and the end of its route; plus every ``unknown`` attempt whose route
        end is not confirmed and whose grant is not reconciled (``unknown_route_holders``)."""
        if rt is None:
            return None  # no runtime to read the ledger from
        return self.slot_ledger(rt, ctx, stage)["free_slots"]

    def slot_ledger(self, rt: RunnerServices, ctx: Any, stage: Any) -> dict[str, Any]:
        """The one slot ledger (ADR 0241): control width, the executor's reported route limit
        and the guardian's open frames, for the worker ``stage`` would run on."""
        from .campaign_salad_slots import ledger

        worker = None
        try:
            worker = self.grant_request(rt, ctx, stage).worker_principal_id or None
        except Exception:  # noqa: BLE001 - a stage with no readable worker scopes to the provider
            worker = None
        campaign = getattr(ctx, "campaign", None)
        project_id = campaign["project_id"] if campaign is not None else None
        return ledger(rt, self, now=rt.now(), project_id=project_id, worker_principal_id=worker)

    def slot_holders(self, rt: RunnerServices) -> list[dict[str, Any]]:
        """Every attempt holding a Salad route slot and why (ADR 0233): ``route_active`` (with
        its phase) for a live route, ``unknown_unreconciled_route_unconfirmed`` for an unknown
        attempt whose grant is unreconciled and whose route end is unconfirmed."""
        live = [
            {
                "attempt_id": row["id"],
                "campaign_id": row["campaign_id"],
                "reason": SLOT_HELD_ROUTE,
                "phase": row["phase"],
            }
            for row in rt.rows(
                f"""SELECT a.id, a.campaign_id, COALESCE(sa.phase,'awaiting_lease') AS phase
                FROM campaign_stage_attempts a
                LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
                WHERE {ROUTE_SLOT_SQL} ORDER BY a.id""",
                route_slot_params(),
            )
        ]
        return live + unknown_route_slot_holders(rt)

    def slot_hold_summary(self, rt: RunnerServices) -> str:
        """Why the slots are held, as counts per reason (for a placement's wait detail)."""
        counts: dict[str, int] = {}
        for holder in self.slot_holders(rt):
            counts[holder["reason"]] = counts.get(holder["reason"], 0) + 1
        return ", ".join(f"{n} {reason}" for reason, n in sorted(counts.items())) or "none"

    def slot_wait_detail(self, rt: RunnerServices, ctx: Any, stage: Any) -> str:
        """The ledger's defer reason or binding limit, with the held slots as counts."""
        from .campaign_salad_slots import held_summary

        entry = self.slot_ledger(rt, ctx, stage)
        why = entry["defer_reason"] or entry["binding_limit"] or "control_width"
        return f"{why}; held: {held_summary(entry)}"

    def slot_free(self, rt: RunnerServices, ctx: Any, stage: Any) -> bool:
        slots = self.free_slots(rt, ctx, stage)
        return slots is None or slots > 0

    def exposure_open(self, connection: sqlite3.Connection, campaign_id: str) -> bool:
        return SaladStageDriver.exposure_open(None, connection, campaign_id)  # type: ignore[arg-type]

    def unresolved_exposure_open(self, connection: sqlite3.Connection, campaign_id: str) -> bool:
        return SaladStageDriver.unresolved_exposure_open(None, connection, campaign_id)  # type: ignore[arg-type]

    def after_tick(self, rt: RunnerServices, ctx: Any) -> None:
        """Late charges are added once by CAS; bounded-hold settlements get confirmed."""
        if ctx is None:
            self.sweep(rt)
            return
        self._translate(lambda: self.driver(rt).late_charges(ctx))

    def evidence_pass(self, rt: RunnerServices, ctx: Any) -> None:
        """Evidence-only Salad work: verify recorded (or late-imported) outcomes and cancel the
        route of an attempt already unknown that was provably never sent (v0.104.0)."""
        self._translate(lambda: self.driver(rt).evidence_pass(ctx))

    def on_settled(
        self, connection: sqlite3.Connection, attempt_id: str, cents: int, stamp: str
    ) -> None:
        """Runs in the settle transaction: record the charge and close the Salad phase.

        An attempt proven unclaimed keeps that phase; any other becomes ``settled``. With a
        Salad settlement policy that is not off, the evidence row of a bounded-hold settlement
        is stored first (it reads the Salad record as it was before this charge initialisation)
        and commits with the settlement; with the policy off that call returns at once."""
        record_settlement_evidence(connection, attempt_id, cents, stamp)
        connection.execute(
            """UPDATE campaign_salad_attempts SET charged_cents=?,
            phase=CASE WHEN phase='unclaimed' THEN phase ELSE 'settled' END,
            revision=revision+1, updated_at=? WHERE attempt_id=?""",
            (cents, stamp, attempt_id),
        )

    # -- unclaimed attempts (ADR 0157) -------------------------------------------------------

    def create_claim_state(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> CreateClaim:
        """Whether a Salad create or start was claimed for the attempt's grant; a pure read.

        ``none`` rests on the same proof the operator's reconcile-unclaimed route checks
        (``salad_unclaimed.unclaimed_proof``) plus this attempt's own Salad record showing no
        provider id, receipt, manifest, evidence or charge and no phase past the route start."""
        row = connection.execute(
            "SELECT * FROM campaign_salad_attempts WHERE attempt_id=?", (attempt["id"],)
        ).fetchone()
        if row is None:
            return CreateClaim("unknown", "no_salad_record")
        if row["provider_id"] is not None:
            return CreateClaim("claimed", "provider_reference")
        if any(
            row[name] is not None
            for name in ("manifest_id", "salad_evidence_digest", "charged_cents")
        ) or (row["live_receipt_digest"] is not None and not _receipt_sent_nothing(row)):
            return CreateClaim("unknown", "salad_record_has_evidence")
        if row["phase"] in UNCLAIMABLE_PHASES:
            return CreateClaim("unknown", "salad_phase")
        org = connection.execute(
            "SELECT org_id FROM campaigns WHERE id=?", (attempt["campaign_id"],)
        ).fetchone()
        if org is None or attempt["grant_id"] is None:
            return CreateClaim("unknown", "no_grant")
        refusal, proof = unclaimed_proof(connection, org["org_id"], attempt["grant_id"])
        if refusal is not None:
            return CreateClaim("claimed" if refusal in CLAIMS else "unknown", refusal)
        if row["operation_id"] not in (None, proof["operation_id"]):
            return CreateClaim("unknown", "operation_mismatch")
        return CreateClaim(
            "none",
            "no_create_or_start_claim",
            proof=PROOF,
            evidence={**proof, "phase": row["phase"]},
        )

    def mark_unclaimed(self, connection: sqlite3.Connection, attempt_id: str, stamp: str) -> None:
        """The Salad record keeps the unclaimed phase through the zero settlement."""
        connection.execute(
            """UPDATE campaign_salad_attempts SET phase='unclaimed', revision=revision+1,
            updated_at=? WHERE attempt_id=?""",
            (stamp, attempt_id),
        )

    # -- class fallback (ADR 0060 addendum) ------------------------------------------------

    def fallback_classes(self, stage: Any) -> int:
        """The stage's profile and its ``alternate_profiles`` (ADR 0151), then the operator
        ``fallback_profiles`` chain of those profiles (none unless the operator file names
        one): one class each. Moves stay bounded by ``retry.max_class_fallbacks``."""
        config = _salad_config(stage)
        if config is None:
            return 1
        return len(profile_order(config)) + len(operator_chain(config, self.profiles))

    def operator_fallback_refusal(
        self, connection: sqlite3.Connection, project_id: str, stage: Any
    ) -> str | None:
        """A closed code when ``stage`` (the approved stage on an operator fallback profile,
        ``stage_on_operator_profile``) may not run there, else None. Read-only; fails closed.

        The cost bound first: the stage's approved per-run hold (``max_exposure_cents``) must be
        within the profile's ``max_run_cents`` (``over_run_cap``); for a CPU profile the operator
        rate over the stage's whole ``max_duration_seconds`` (the CPU worst case ``check_stage``
        computes) must be within that hold, and the hold of every attempt the approved worst case
        allows (``retry.hold_attempts``) within the profile's ``max_task_cents``
        (``fallback_over_hold``). Then every other check an approved profile passes at submit
        (``_check_profile``: tenant, worker, kind, credential, input trust and public-artifact
        guards, image allowlist): any refusal is ``fallback_refused``."""
        config = _salad_config(stage)
        profiles = self.profiles
        profile = None if config is None or profiles is None else profiles.get(config.profile)
        if profile is None:
            return "profile_unavailable"
        try:
            hold = int(stage.max_exposure_cents)
            if hold > profile.max_run_cents:
                return "over_run_cap"
            if config.gpu or profile.gpu:
                return "fallback_refused"  # operator fallbacks are CPU-only (static rates)
            if profile.estimated_cents(int(stage.max_duration_seconds)) > hold:
                return "fallback_over_hold"
            if hold * int(stage.retry.hold_attempts) > profile.max_task_cents:
                return "fallback_over_hold"
            self._check_profile(connection, project_id, stage, config, config.profile)
        except Conflict:
            return "fallback_refused"
        except Exception:  # noqa: BLE001 - anything unreadable is not covered
            return "fallback_refused"
        return None

    def prestart_failure(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> str | None:
        """A closed reason when this attempt provably never started, else None.

        Proof, all from control's own records: the attempt's route (read within the campaign's
        own organization and project) carries no ``start`` effect (an effect is committed as
        an intent before the provider is called, so none means the start call never happened)
        and was never reallocated, and the executor's live receipt did not pass and names the
        pre-start step that failed (or the provider's create rejection)."""
        receipt = self._prestart_record(
            lambda sql, params: connection.execute(sql, params).fetchone(), attempt
        )
        if receipt is None:
            return None
        if receipt.get("platform_fault") is not None:
            # ADR 0235: a certificate failure or our own fault before connecting fails the same
            # way on every class and candidate: never a fallback trigger.
            return None
        if receipt.get("create_rejection") is not None:
            return "create_rejected"
        failure = receipt.get("prestart_failure")
        code = failure.get("class") if isinstance(failure, dict) else None
        return code if code in PRESTART_FAILURE_CLASSES else None

    @staticmethod
    def _prestart_record(fetch: Any, attempt: Mapping[str, Any]) -> dict[str, Any] | None:
        """The attempt's failed live receipt when control's own records prove it never started
        (the route, read within the campaign's organization and project, carries no ``start``
        effect and was never reallocated), else None. ``fetch(sql, params)`` returns one row."""
        row = fetch(
            "SELECT route_id, live_receipt_json FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        )
        if row is None or row["route_id"] is None or row["live_receipt_json"] is None:
            return None
        found = fetch(
            """SELECT e.payload_json FROM events e JOIN campaigns c ON c.id=?
            WHERE e.event_type='remote_execution.state' AND e.org_id=c.org_id
            AND e.project_id=c.project_id AND json_extract(e.payload_json,'$.id')=?
            ORDER BY e.cursor DESC LIMIT 1""",
            (attempt["campaign_id"], row["route_id"]),
        )
        if found is None:
            return None
        state = json.loads(found["payload_json"])
        effects = state.get("effects")
        if (
            not isinstance(effects, list)
            or state.get("reallocated")
            or any(not isinstance(e, dict) or e.get("action") == "start" for e in effects)
        ):
            return None
        receipt = json.loads(row["live_receipt_json"])
        if not isinstance(receipt, dict) or receipt.get("status") == "passed":
            return None
        return receipt

    def cpu_profile(self, stage: Any) -> bool:
        """True only when ``stage``'s Salad block and its operator profile are both CPU (no
        GPU class); anything unreadable is False. Read-only."""
        try:
            config = _salad_config(stage)
            profile = (
                None
                if config is None or self.profiles is None
                else (self.profiles.get(config.profile))
            )
            return profile is not None and not config.gpu and not profile.gpu
        except Exception:  # noqa: BLE001 - unreadable is not a CPU profile
            return False

    def allocation_timeout_evidence(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any], stage: Any
    ) -> dict[str, Any] | None:
        """Closed evidence that this attempt's started group never got an instance and accrued
        nothing, else None. Read-only; every missing, malformed or ambiguous record is None.

        ``stage`` is the approved stage on the profile the attempt ran on. All of, from
        control's own records (the one exception to ADR 0169 point 3 reads only these):

        - the stage runs on a CPU profile (``cpu_profile``; GPU stages keep the strict rule);
        - the attempt's verdict is ``failed`` and it settled under ``guardian_bounded_hold``,
          which the settlement path records only after control's own guardian read said
          ``stopped`` (``SaladStageDriver._read_verdict``), and its frame carries that read's
          verdict digest;
        - the executor's recorded guardian final validates (``_GuardianFinal``), carries the
          guardian's own ``allocation_timeout`` (its deadline fired: by the guardian's rules no
          instance, allocation or running time was ever seen), status ``stopped``, no orphan,
          uncertain allocation, pending escalation, budget fence or unknown rate, no billed
          cost, no pre-start re-bind (an allocation once existed) and an estimate that parses
          to exactly zero;
        - the attempt's route (read within the campaign's own organization and project) was
          never reallocated, and the executor's live receipt did not pass."""
        from decimal import Decimal, InvalidOperation

        from pydantic import ValidationError

        from . import execution_frames as frames
        from .campaign_salad_commands import _GuardianFinal

        if not self.cpu_profile(stage):
            return None
        if attempt.get("salad_verdict") != "failed":
            return None
        if attempt.get("settlement_basis") != "guardian_bounded_hold":
            return None
        if type(attempt.get("settled_cents")) is not int:
            return None
        row = connection.execute(
            """SELECT sa.route_id, sa.live_receipt_json, sa.guardian_final_json, c.org_id,
            c.project_id FROM campaign_salad_attempts sa
            JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
            JOIN campaigns c ON c.id = a.campaign_id
            WHERE sa.attempt_id=? AND a.campaign_id=?""",
            (attempt["id"], attempt["campaign_id"]),
        ).fetchone()
        if (
            row is None
            or row["route_id"] is None
            or row["live_receipt_json"] is None
            or row["guardian_final_json"] is None
        ):
            return None
        try:
            final = _GuardianFinal.model_validate_json(row["guardian_final_json"])
            estimate = Decimal(final.estimated_exposure_cents or "")
        except (ValidationError, ValueError, InvalidOperation):
            return None
        timeout = final.allocation_timeout
        if (
            timeout is None
            or final.status != "stopped"
            or final.orphan
            or final.allocation_uncertain
            or final.escalation_pending
            or final.budget_fenced
            or final.rate_unknown
            or final.actual_billed_cost_cents is not None
            # A group the guardian re-bound to a new allocation was allocated once: never "never
            # allocated", whatever else its final says.
            or final.prestart_rebinds is not None
            or not estimate.is_finite()
            or estimate != 0
        ):
            return None
        frame = frames.frame_for_attempt(
            connection, attempt["id"], frames.Tenant(row["org_id"], row["project_id"])
        )
        if frame is None or frame.get("guardian_verdict_digest") is None:
            return None
        found = connection.execute(
            """SELECT payload_json FROM events WHERE event_type='remote_execution.state'
            AND org_id=? AND project_id=? AND json_extract(payload_json,'$.id')=?
            ORDER BY cursor DESC LIMIT 1""",
            (row["org_id"], row["project_id"], row["route_id"]),
        ).fetchone()
        if found is None:
            return None
        try:
            state = json.loads(found["payload_json"])
            receipt = json.loads(row["live_receipt_json"])
        except ValueError:
            return None
        if not isinstance(state, dict) or state.get("reallocated", False) is not False:
            return None
        if not isinstance(receipt, dict) or receipt.get("status") in (None, "passed"):
            return None
        return {
            "route_id": row["route_id"],
            "guardian_status": final.status,
            "guardian_verdict_digest": frame["guardian_verdict_digest"],
            "allocation_timeout": {
                "elapsed_seconds": timeout.elapsed_seconds,
                "deadline_seconds": timeout.deadline_seconds,
            },
        }

    def placement_capability(self, stage: Any) -> PlacementCapability:
        """Rented capacity; CPU or GPU as the stage's own Salad block says (ADR 0088)."""
        return PlacementCapability("remote", "gpu" if salad_config(stage).gpu else "cpu")

    def allocation_class(self, stage: Any) -> str | None:
        """The GPU class this stage's operator profile requests (ADR 0148), or None for a CPU
        profile, an unknown profile or no profiles. Read-only; never raises."""
        if self.profiles is None:
            return None
        try:
            profile = self.profiles.get(salad_config(stage).profile)
        except Exception:  # noqa: BLE001 - a malformed stage block has no class
            return None
        return None if profile is None else profile.gpu_class

    def sweep(self, rt: RunnerServices) -> None:
        """Confirm bounded-hold settlements of terminal campaigns (events only), then ask
        the guardian to delete a bounded number of settled container groups and to close the
        billable frames of attempts control has settled or proven unclaimed."""
        from .campaign_runner import _LeaseLost

        self.driver(rt).sweep_unconfirmed()
        if self.settled_group_cleanup and self.guardian_reader is not None:
            from .salad_settled_cleanup import sweep_settled_groups

            sweep_settled_groups(rt, self.guardian_reader)
        if self.guardian_reader is not None:
            # Control settled these attempts; the guardian's billable-frame fence follows
            # (ADR 0287). A failed sweep releases nothing: the frames stay fenced (fail closed).
            from .salad_frame_release import release_settled_frames

            try:
                release_settled_frames(rt, self.guardian_reader)
            except _LeaseLost:
                raise
            except Exception as error:  # noqa: BLE001 - the next sweep asks again
                log.error("guardian frame release sweep failed: %s", loop_error_label(error))

    # -- receipts ---------------------------------------------------------------------------

    def receipt_fields(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> dict[str, Any]:
        row = connection.execute(
            "SELECT phase, route_id, guardian_final_json, live_receipt_json "
            "FROM campaign_salad_attempts "
            "WHERE attempt_id=?",
            (attempt["id"],),
        ).fetchone()
        estimate = None
        if row is not None and row["guardian_final_json"] is not None:
            final = json.loads(row["guardian_final_json"])
            # The recorded guardian estimate, labelled as not an invoice.
            estimate = {
                "estimated_exposure_cents": final.get("estimated_exposure_cents"),
                "published_hourly_rate_usd": final.get("published_hourly_rate_usd"),
                "label": "estimate_not_invoice",
            }
        fields = {
            "salad_verdict": attempt["salad_verdict"],
            "salad_evidence_digest": attempt["salad_evidence_digest"],
            "salad_phase": row["phase"] if row else None,
            "salad_route_id": row["route_id"] if row else None,
            "guardian_estimate": estimate,
        }
        if row is not None and row["guardian_final_json"] is not None:
            timeout = final.get("allocation_timeout")
            if timeout:
                # Reason, how long the guardian waited, and (guardian_estimate above) the spend
                # so far; absent unless the guardian cancelled for lack of an allocation.
                fields["allocation_timeout"] = {"reason": "allocation_timeout", **timeout}
            for key in ("start_failure", "start_events"):
                if final.get(key):
                    # Closed tokens only (event names, exit codes, machine count).
                    fields["guardian_" + key] = final[key]
            if final.get("never_allocated") is True:
                # The recorded final's own ADR 0225 marker, as stored (whether a recorded events
                # read contradicts it is the class's question, not this field's).
                fields["guardian_never_allocated"] = True
            first_cause = closed_stop_cause(final.get("stop_cause"))
            if first_cause is not None:
                # The guardian's first stop cause as control recorded it (a live receipt's
                # ``guardian_stop_cause`` is only the last cause its run read).
                fields["guardian_first_stop_cause"] = first_cause
            exited = container_exit_receipt(final.get("start_events"), final.get("container_log"))
            if exited is not None:
                fields["guardian_container_exit"] = exited
            rebinds = final.get("prestart_rebinds")
            if rebinds:
                # Recorded by the guardian: an allocation change before anything ran, re-bound.
                fields["guardian_prestart_rebinds"] = rebinds
        cancel_class = _driver_cancel_class(row["live_receipt_json"] if row else None)
        if cancel_class is not None:
            # Reporting only: the live-check driver's own cancel cause class from the stored
            # receipt; nothing in control reads it for settlement or classification.
            fields["driver_cancel_class"] = cancel_class
        termination = self._termination(connection, attempt, row)
        if termination is not None:
            # ADR 0149: only on a reallocated route, so every other receipt keeps its shape.
            fields["salad_termination"] = termination
        bound = self._late_bound_inputs(connection, attempt)
        if bound is not None:
            fields["late_bound_inputs"] = bound
        return fields

    @staticmethod
    def _termination(
        connection: sqlite3.Connection, attempt: Mapping[str, Any], row: Any
    ) -> dict[str, Any] | None:
        """Control's own reading of the route's provider readbacks, tenant-scoped."""
        from .salad_termination import provider_termination

        if row is None or row["route_id"] is None:
            return None
        found = connection.execute(
            """SELECT e.payload_json FROM events e JOIN campaigns c ON c.id=?
            WHERE e.event_type='remote_execution.state' AND e.org_id=c.org_id
            AND e.project_id=c.project_id AND json_extract(e.payload_json,'$.id')=?
            ORDER BY e.cursor DESC LIMIT 1""",
            (attempt.get("campaign_id"), row["route_id"]),
        ).fetchone()
        if found is None:
            return None
        reading = provider_termination(json.loads(found["payload_json"]))
        if reading.status == "not_applicable":
            return None
        view = reading.as_dict()
        view["hold_released"] = attempt.get("settled_cents") is not None
        return view

    @staticmethod
    def _late_bound_inputs(
        connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """The stage-output inputs the driver resolved and checked for this attempt's stage
        (source stage, output name, sha256, bytes), with the composed snapshot digest the
        route named; None for a stage without late-bound inputs. Read from the recorded event,
        scoped to the campaign's project."""
        campaign = connection.execute(
            "SELECT project_id FROM campaigns WHERE id=?", (attempt["campaign_id"],)
        ).fetchone()
        if campaign is None:
            return None
        found = connection.execute(
            """SELECT payload_json FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json, '$.campaign_id') = ?
            AND json_extract(payload_json, '$.stage_key') = ?
            ORDER BY cursor DESC LIMIT 1""",
            (
                campaign["project_id"],
                LATE_BOUND_EVENT,
                attempt["campaign_id"],
                attempt["stage_key"],
            ),
        ).fetchone()
        if found is None:
            return None
        payload = json.loads(found["payload_json"])
        return {
            "snapshot_digest": payload.get("snapshot_digest"),
            "snapshot_bytes": payload.get("snapshot_bytes"),
            "max_bytes": payload.get("max_bytes"),
            "inputs": [
                {
                    name: item.get(name)
                    for name in ("name", "source_stage", "output", "digest", "bytes", "data_class")
                }
                for item in payload.get("inputs", [])
            ],
        }

    @staticmethod
    def _translate(call):
        """The runner's wait signal is the protocol's ``Waiting`` (one type), so nothing
        needs translating; the hook stays for the driver call sites."""
        return call()


_REGISTERED: list[bool] = []


def register_provider_instance(
    profiles: SaladCampaignProfiles | None = None,
    credential_directory: str | None = None,
    guardian_reader: Any = None,
    route_width: int | None = None,
    settled_group_cleanup: bool = True,
    guardian_frames: int = 1,
    charge_deadline_seconds: int = CHARGE_DEADLINE_SECONDS,
    first_step_requeue_minutes: int | None = None,
) -> ComputeProvider:
    """Register (or replace, when this module registered it before) the ``salad`` provider."""
    candidate = SaladRouteProvider(
        profiles,
        credential_directory,
        guardian_reader,
        route_width=route_width,
        settled_group_cleanup=settled_group_cleanup,
        guardian_frames=guardian_frames,
        charge_deadline_seconds=charge_deadline_seconds,
        first_step_requeue_minutes=first_step_requeue_minutes,
    )
    instance = replace_provider(candidate) if _REGISTERED else register_provider(candidate)
    if not _REGISTERED:
        _REGISTERED.append(True)
    return instance


def register_from_config(config: dict | None) -> None:
    """Register ``salad`` from the operator's ``--campaign-providers`` document.

    ``salad_profiles`` holds a ``tessera.salad.campaign-profiles.v1`` document. Without
    it the provider is registered and refuses every Salad stage as not enabled. Calling
    it again replaces the instance; the id may not belong to another provider.
    """
    profiles = None
    if config and config.get("salad_profiles") is not None:
        profiles = SaladCampaignProfiles.model_validate(config["salad_profiles"])
    if not _REGISTERED:
        try:
            get_provider(PROVIDER_ID)
        except KeyError:
            pass
        else:
            raise ValueError(f"Provider id {PROVIDER_ID!r} is already registered")
    directory = (config or {}).get("salad_credential_directory")
    if directory is not None and (not isinstance(directory, str) or not directory.startswith("/")):
        raise ValueError("salad_credential_directory must be an absolute path")
    reader = None
    guardian_read = (config or {}).get("salad_guardian_read")
    if guardian_read is not None:
        if not isinstance(guardian_read, str) or not guardian_read.startswith("/"):
            raise ValueError("salad_guardian_read must be an absolute path")
        from .guardian_record_reader import build_https_reader

        reader = build_https_reader(guardian_read)
    guardian_reads = (config or {}).get("salad_guardian_reads")
    if guardian_reads is not None:
        # Several executor/guardian pairs on one Salad organization: control asks the one
        # guardian that holds each reservation (``GuardianReaderSet``). Exclusive with the
        # single ``salad_guardian_read``.
        if guardian_read is not None:
            raise ValueError("set salad_guardian_read or salad_guardian_reads, not both")
        from .guardian_record_reader import build_https_reader_set

        reader = build_https_reader_set(guardian_reads)
    width = (config or {}).get("salad_max_concurrent_routes")
    if width is not None and (not is_route_width(width)):
        raise ValueError("salad_max_concurrent_routes " + ROUTE_WIDTH_ERROR)
    cleanup = _settled_group_cleanup(config)
    frames = _guardian_frames(config)
    register_provider_instance(
        profiles,
        directory,
        reader,
        route_width=width,
        settled_group_cleanup=cleanup,
        guardian_frames=frames,
        charge_deadline_seconds=_charge_deadline_seconds(config),
        first_step_requeue_minutes=first_step_requeue.requeue_minutes(config),
    )


CHARGE_DEADLINE_MIN = 300
CHARGE_DEADLINE_MAX = 86400


def _charge_deadline_seconds(document: dict | None) -> int:
    """``salad_charge_deadline_seconds`` (ADR 0284): an integer from 300 to 86400 seconds (a
    bool is refused); absent or null is the ADR 0216 default."""
    value = (document or {}).get("salad_charge_deadline_seconds")
    if value is None:
        return CHARGE_DEADLINE_SECONDS
    if type(value) is not int or not CHARGE_DEADLINE_MIN <= value <= CHARGE_DEADLINE_MAX:
        raise ValueError(
            "salad_charge_deadline_seconds must be an integer from "
            f"{CHARGE_DEADLINE_MIN} to {CHARGE_DEADLINE_MAX}"
        )
    return value


def _guardian_frames(document: dict | None) -> int:
    """``salad_guardian_max_open_billable_frames``: the guardian's frame count as the operator
    records it for control, an integer from 1 to the guardian's limit; absent or null is 1."""
    value = (document or {}).get("salad_guardian_max_open_billable_frames")
    if value is None:
        return 1
    from .worker_models import SALAD_GUARDIAN_FRAMES_MAX

    if type(value) is not int or not 1 <= value <= SALAD_GUARDIAN_FRAMES_MAX:
        raise ValueError(
            "salad_guardian_max_open_billable_frames must be an integer from 1 to "
            f"{SALAD_GUARDIAN_FRAMES_MAX}"
        )
    return value


def _settled_group_cleanup(document: dict | None) -> bool:
    """``salad_settled_group_cleanup``: a boolean, default on (absent or null)."""
    value = (document or {}).get("salad_settled_group_cleanup")
    if value is None:
        return True
    if type(value) is not bool:
        raise ValueError("salad_settled_group_cleanup must be a boolean")
    return value


def config_sections() -> tuple[ConfigSection, ...]:
    """Salad campaign profiles in the operator file (ADR 0081)."""

    def validate(document: dict) -> None:
        if document.get("salad_profiles") is not None:
            SaladCampaignProfiles.model_validate(document["salad_profiles"])
        width = document.get("salad_max_concurrent_routes")
        if width is not None and (not is_route_width(width)):
            raise ValueError("salad_max_concurrent_routes " + ROUTE_WIDTH_ERROR)
        _settled_group_cleanup(document)
        _guardian_frames(document)
        _charge_deadline_seconds(document)
        first_step_requeue.requeue_minutes(document)

    def describe(entry: dict) -> dict:
        profile = SaladCampaignProfile.model_validate(entry)
        return {
            "resource_class": "gpu" if profile.gpu else "cpu",
            "gpu_class": profile.gpu_class,
            "cpu_millicores": profile.cpu_millicores,
            "vcpus": profile.vcpus,
            "memory_mb": profile.memory_mb,
            "priority": profile.salad_priority if profile.gpu else None,
            "require_declared_vcpus": profile.require_declared_vcpus,
            "verify_cpu_quota": profile.verify_cpu_quota,
            "disk_mb": profile.disk_mb,
            "route_max_seconds": profile.route_max_seconds,
            "max_run_cents": profile.max_run_cents,
            "max_task_cents": profile.max_task_cents,
            "allowed_image_digests": list(profile.allowed_image_digests),
            "max_image_pull_bytes": profile.max_image_pull_bytes,
            "strict_image_pull": profile.strict_image_pull,
            "credential_reference": profile.credential_reference,
            "custody_host": profile.custody_host,
            "stage_adapter": getattr(profile, "stage_adapter", None) is not None,
        }

    return (
        ConfigSection(
            name="salad-profile",
            provider=PROVIDER_ID,
            path=("salad_profiles", "profiles"),
            key_field="name",
            model=SaladCampaignProfile,
            validate=validate,
            describe=describe,
            worker=lambda entry: entry.get("worker_principal_id"),
            container=lambda: {"schema": PROFILES_SCHEMA, "profiles": []},
            scope="organization",
        ),
    )


try:
    get_provider(PROVIDER_ID)
except KeyError:
    register_from_config(None)
