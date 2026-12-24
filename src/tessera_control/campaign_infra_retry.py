"""Infrastructure retries of a campaign stage (ADR 0058).

A stage attempt can end because the infrastructure under it failed, not because the task
did: the engine or the kernel killed the container (exit 137, the out-of-memory killer
among them). The runner then retries the stage itself, within a bound the approved spec
sets (``retry.infra_retries``: 0 unless set; for a Salad stage that leaves it unset, 3 written at
submit when the campaign cap covers the stage's worst case, else 2, ADR 0215 and ADR 0316), and
nothing else qualifies: a task failure, a
refused step, a policy denial or a budget refusal is never retried here, and a failure
whose effect is unknown stays with a person.

Each retry is a new attempt with its own hold (charged against the campaign budget and the
project limits like any attempt), its own receipt entry and the reason recorded; it never
uses a scientific retry. Where the spec names ``reroute_providers`` the next attempt may
run on one of those registered providers instead, never on one it does not name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .campaign_held_reason import (
    HOLDOUT_RELEASED,
    IN_PLACE_RETRY,
    INFRA_RETRIES_EXHAUSTED,
    NOT_INFRASTRUCTURE,
)

INFRA_PREFIX = "infra_"
INFRA_CONTAINER_KILLED = "infra_container_killed"
# ADR 0067: a stage that stopped because it reached a resource limit (its time budget, as its
# own stop metric reports, or a kill at the stage time limit or for memory).
INFRA_RESOURCE_LIMIT = "infra_resource_limit"
# No instance was allocated before the provider's allocation deadline: a placement failure, bounded
# by ``retry.infra_retries`` and rerouted like any infrastructure failure, never a task failure.
INFRA_ALLOCATION_TIMEOUT = "infra_allocation_timeout"
# ADR 0205 amendment: a Salad create the trusted server refused at its use-time admission, before
# any provider call, unwound at zero as unclaimed. With an infrastructure retry left it takes one
# (never a scientific retry); with none it keeps ``t1_salad_unclaimed`` as before.
INFRA_SALAD_CREATE_NOT_SENT = "infra_salad_create_not_sent"
RESOURCE_LIMIT_CLASSES = frozenset({INFRA_CONTAINER_KILLED, INFRA_RESOURCE_LIMIT})


# ADR 0179: the provider moved the instance before any custody work (begin-once, an input
# served, an output requested or written). Nothing was produced or received, so a FRESH attempt
# on a new instance may retry it; the old instance is never re-bound. Bounded by
# ``retry.max_reallocation_retries``, and every attempt keeps its own hold under the budget cap.
REALLOCATED_PRECUSTODY = "provider_reallocated_before_custody"

# ADR 0300: its sibling. The container exited with code 1 before any custody work, on the
# guardian's own positive word (custody never began, nothing served or written), with the frame
# closed, no output kept and at most one machine in the events record, whichever stop cause the
# guardian saw first (``allocation_changed`` or ``container_exited_nonzero``). A startup failure:
# it counts against the stage's startup pool (``retry.startup_pool``) with the 1/3/10-minute
# backoff, never against ``retry.infra_retries``.
INFRA_SALAD_EXIT_BEFORE_CUSTODY = "infra_salad_exit_before_custody"
# ADR 0303: the guardian's closed record positively shows that nothing ran after the claim: no
# custody (storage) work began, no output was kept and no exit was recorded. The stage's code
# cannot have run, so the attempt is a startup failure in the same pool, never a permanent class.
INFRA_SALAD_STARTUP_NO_WORK = "infra_salad_startup_no_work"
# Failure classes that spend the stage's startup pool, never ``retry.infra_retries``.
STARTUP_POOL_CLASSES = frozenset(
    {REALLOCATED_PRECUSTODY, INFRA_SALAD_EXIT_BEFORE_CUSTODY, INFRA_SALAD_STARTUP_NO_WORK}
)
# Startup-pool classes that always wait the startup backoff (no approved immediate retry).
STARTUP_BACKOFF_CLASSES = frozenset({INFRA_SALAD_EXIT_BEFORE_CUSTODY, INFRA_SALAD_STARTUP_NO_WORK})


# ADR (post-start interruption): the provider moved or interrupted the instance AFTER custody
# work began and its own read confirmed the stop. Outputs of that attempt are never accepted
# (the verdict is never ``ok``) and its claim is single-use, so the retry is a new operation with
# its own claim and hold. It spends one ``retry.infra_retries`` like any infrastructure failure,
# so ``max_attempts + infra_retries + max_class_fallbacks`` stays the upper bound.
SALAD_INTERRUPTED = "salad_interrupted"


# The provider itself moved the route's instance (the route recorded a reallocation and the
# provider's own read confirmed the stop) but the live receipt cannot place the move before or
# after custody work (no guardian allocation-change word, or custody unknown). Outputs are never
# accepted, so this is infrastructure, never the stage's logic: a fresh attempt (new operation,
# own claim and hold) may retry it within ``retry.infra_retries``. It settles like any other
# failed attempt (the whole bounded hold, or a recorded charge), never at an interruption's
# accrued estimate.
INFRA_SALAD_REALLOCATED = "infra_salad_reallocated"


# The route limit stopped a group whose machine was placed but whose workload never got to run
# (seen running for at most PROVISIONING_OVERRUN_RUNNING_SECONDS, and the guardian's adapter says
# no custody work began): a slow image pull or start ate the route window. Infrastructure, never
# the stage's logic: retried within ``retry.infra_retries`` (then the class/profile fallback),
# settled at the guardian's accrued estimate like a never-placed group.
INFRA_SALAD_PROVISIONING_OVERRUN = "infra_salad_provisioning_overrun"
PROVISIONING_OVERRUN_RUNNING_SECONDS = 60

# ADR 0299: the guardian stopped a group whose machine was assigned but whose workload made no
# custody call within the first-call deadline (stop cause ``start_silent``). The stage's code
# cannot run before its first custody call, so this is infrastructure: retried within
# ``retry.infra_retries`` with the startup backoff, settled as any failed attempt (the bounded
# hold or the recorded charge), never at an accrued estimate.
INFRA_SALAD_START_SILENT = "infra_salad_start_silent"
START_SILENT_CAUSE = "start_silent"
_START_SILENT_KEYS = frozenset(
    {"elapsed_seconds", "deadline_seconds", "instance_seen", "first_running"}
)

# The guardian's IPC was unavailable (a restart) while the trusted server minted the input ticket
# or confirmed its delivery, so the live check failed before any start effect: an outage of our
# own infrastructure, never the stage's logic. Retried within ``retry.infra_retries``; the
# receipt names the class and the exception type (``GuardianUnavailable``). Settles as the
# receipt's failed attempt always did (never a new charge or a zeroed estimate).
INFRA_SALAD_GUARDIAN_UNAVAILABLE = "infra_salad_guardian_unavailable"
GUARDIAN_UNAVAILABLE_PRESTART_CLASSES = frozenset(
    {"ticket_mint_failed", "input_delivery_unconfirmed"}
)

# ADR 0288: the fresh provider preflight in front of a create or start (reads only) still failed
# after its retry budget with a 429, a 5xx, a timeout or a connection failure, so no create or
# start was sent: the provider API's availability, never the stage's logic. Retried within
# ``retry.infra_retries``. Only a receipt that proves no start was dispatched, with a pre-start
# failure at the create or start step raised by the provider read (``ProviderReadUnavailable``,
# or its stale-preflight subclass) and a retryable status or connection class, selects it; any
# other 4xx (403, 404 ...), a malformed or mismatched read or an unrecorded status does not.
INFRA_SALAD_PROVIDER_READ_UNAVAILABLE = "infra_salad_provider_read_unavailable"
PROVIDER_READ_UNAVAILABLE_PRESTART_CLASSES = frozenset({"create_failed", "start_failed"})
PROVIDER_READ_UNAVAILABLE_EXCEPTIONS = frozenset({"ProviderReadUnavailable", "PreflightStale"})
PROVIDER_READ_CONNECTION_CLASSES = frozenset({"dns", "connect", "tls", "read_timeout", "reset"})


def provider_read_retryable(record: object) -> bool:
    """True for a receipt's ``prestart_failure`` record that is a retryable provider-read outage
    (see ``INFRA_SALAD_PROVIDER_READ_UNAVAILABLE``); never for a non-429 4xx."""
    if type(record) is not dict:
        return False
    if (
        record.get("class") not in PROVIDER_READ_UNAVAILABLE_PRESTART_CLASSES
        or record.get("exception") not in PROVIDER_READ_UNAVAILABLE_EXCEPTIONS
    ):
        return False
    read = record.get("provider_read")
    if type(read) is not dict or read.get("reason") not in {"provider_unavailable", "timeout"}:
        return False
    status = read.get("http_status")
    if type(status) is int:
        return status == 429 or 500 <= status <= 599
    if read.get("reason") == "timeout" and read.get("detail") is None:
        return True  # the stale-preflight timeout: no status, never sent
    connection = read.get("connection_class")
    return connection in PROVIDER_READ_CONNECTION_CLASSES or read.get("detail") in {
        "timeout",
        "reset",
    }


# The Salad safety plane (guardian or safety service) stopped the route for its own health, not
# for anything the stage did: control fell silent, the service restarted, the provider or the
# published rate could not be read, the service clock was uncertain, the frame's own loop pass
# failed closed, or the service could not read its own aggregate accounting
# (``accounting_unavailable``: fenced fail-closed, but the cap was never shown breached). The stop
# is correct and fail-closed; it is not evidence about the stage. Only the guardian's FIRST
# recorded stop cause, carried on the executor's recorded guardian final (``safety_stop_cause``)
# and validated against this closed table, selects the class; a cause only on the live receipt
# never does. Retried within ``retry.infra_retries`` (then the class/profile fallback). Settlement
# is unchanged: the whole bounded hold on a clean final, or a recorded charge. Never in this table:
# ``cost_cap``, ``total_cap``, ``deadline``, ``control_cancel``, ``workload_failed:*``,
# ``start_failure_suspected``, ``allocation_changed`` or ``allocation_timeout`` (each has its own
# class or is the stage's own).
INFRA_SALAD_SAFETY_STOP = "infra_salad_safety_stop"
SAFETY_STOP_CAUSES = frozenset(
    {
        "heartbeat_silence",
        "control_disconnect",
        "missed_poll",
        "clock_uncertain",
        "guardian_restart",
        "loop_frame_failed",
        "rate_unknown",
        "provider_unknown",
        "provider_unavailable",
        "accounting_unavailable",
    }
)

# ADR 0212: the route never confirmed its termination, but the guardian's own recorded final
# says the safety service closed the frame by its provider-confirmed reconcile (a fresh exact
# read of the group stopped with zero instances) after the allocation became uncertain, and no
# output was retained, sealed or collected. Nothing of the run can be accepted and its spend has
# ended, so it is infrastructure: a fresh attempt (new operation, own claim and hold) may retry
# it within ``retry.infra_retries``. It settles at the guardian's recorded estimate rounded up,
# at least one cent, within the hold (provisional, like every guardian-bounded settlement).
# ``campaign_salad.reconciled_no_output_refusal`` holds the fail-closed conditions.
INFRA_SALAD_RECONCILED_NO_OUTPUT = "infra_salad_reconciled_no_output"

# ADR 0225: the route ended at its deadline or by the provider's own stop and the guardian's
# closed frame says no machine was ever placed, none seen running and no custody begun. Nothing
# ran, so it is provider capacity, never the stage: a fresh attempt (own claim and hold) retries
# within ``retry.infra_retries``. It settles at the guardian's recorded estimate, never above the
# hold (provisional, like every guardian-bounded settlement).
INFRA_SALAD_NEVER_ALLOCATED = "infra_salad_never_allocated"
RECONCILED_NO_OUTPUT_REASON = "provider_reconciled_no_output"

# ADR 0216: a person reconciled an unknown attempt as retryable infrastructure through the
# dedicated route (``POST /execution-grants/{id}/reconcile-retryable-salad``), which settles the
# grant at the guardian's bound (the hold; never a caller-supplied amount) only when the guardian's
# final says the frame closed and no output was kept. The runner then retries the stage within
# ``retry.infra_retries`` (never a scientific retry); with none left the stage alone fails under
# this class. The route's event, keyed by grant, is the marker the runner reads.
INFRA_RECONCILED_RETRYABLE = "infra_reconciled_retryable"
RETRYABLE_RECONCILE_EVENT = "execution.grant_reconciled_retryable_infra"
# ADR 0212 addendum: the route's live check is gone (the executor crashed, was killed for memory,
# rebooted or timed the child out) with no receipt on the executor's disk, and the guardian's own
# final for the route is terminal: ``stopped`` (the exact group stopped), or ``reconciled`` by the
# safety service's provider-confirmed close. Nothing of the run can be imported (an executor
# finishes only from a receipt) and its spend has ended, so it is infrastructure: a fresh attempt
# may retry it within ``retry.infra_retries``. It settles at the guardian's recorded estimate
# rounded up, at least one cent, within the hold (provisional). ``campaign_salad.
# route_lost_no_output_refusal`` holds the fail-closed conditions.
INFRA_SALAD_EXECUTOR_LOST = "infra_salad_executor_lost"
EXECUTOR_LOST_REASON = "live_check_lost_no_receipt"
# ADR 0227: the GPU runtime exited non-zero at its input read or a custody call on a frame the
# provider did not move, and the guardian recorded that it refused bound-workload calls because its
# own fresh provider read failed or timed out (``workload_read_failures``). The stage's code did
# not fail; a fresh attempt may retry within ``retry.infra_retries``. Settlement is unchanged (the
# whole bounded hold on a clean final, or a recorded charge).
INFRA_SALAD_PROVIDER_READ_FAILED = "infra_salad_provider_read_failed"
# ADR 0293: the GPU runtime exited non-zero at a custody call (reason ``custody``, never
# ``entry``) on a frame the provider did not move, no output was kept, and the guardian's own
# record says it answered the run's own begin-once/retain call late (``workload_late``: served
# after the loop left its listener unattended on its own work past the client timeout), no later
# call was served on time since and it fell at most 360 s before the exit
# (``workload_late_lead_seconds``). The stage's code did not fail; a fresh attempt may retry
# within ``retry.infra_retries``. Settlement is unchanged (the whole bounded hold on a clean final).
INFRA_SALAD_GUARDIAN_LATE = "infra_salad_guardian_late"
# ADR 0315: the GPU runtime REPORTED (POST /v1/workload/failed, so no process exit is recorded) an
# ``input`` or ``custody`` failure, no output was kept, and the guardian's own final shows trouble
# on its side of the custody channel: provider-read refusals of the run's calls, its late answer,
# or an input pull it served only part of. The stage's code did not fail; a fresh attempt may
# retry within ``retry.infra_retries``. Settlement is unchanged (the whole bounded hold on a clean
# final, or a recorded charge), as every other retryable Salad infrastructure class.
INFRA_SALAD_CUSTODY_UNAVAILABLE = "infra_salad_custody_unavailable"
# ADR 0278: a not-passed Salad run whose exact group the provider confirmed stopped, which kept no
# output and whose stop was not the stage's own, in a stage that opted in
# (``retry.retry_salad_stopped_no_output``). Infrastructure: a fresh attempt retries it within
# ``retry.infra_retries``; settlement is unchanged from ``salad_not_passed``.
# ``campaign_salad_stop_retry.stopped_no_output_refusal`` holds the fail-closed conditions.
INFRA_SALAD_STOPPED_NO_OUTPUT = "infra_salad_stopped_no_output"
# The ADR 0212 family: attempts settled at the guardian's bound with no worker-confirmed exit.
GUARDIAN_CLOSED_NO_OUTPUT_CLASSES = (INFRA_SALAD_RECONCILED_NO_OUTPUT, INFRA_SALAD_EXECUTOR_LOST)

# ADR 0328: a reported ``workload_failed:custody`` (no exit code, no output or manifest kept, no
# content refusal) that no guardian-side evidence explains. The stage's own code never produces
# ``custody``, so the platform resubmits the stage at most MAX_CUSTODY_RESUBMITS times (counted
# from the stage's own attempt rows of this class), each within ``retry.infra_retries``, the
# attempt-number cap and the campaign budget. Settlement is unchanged from ``salad_not_passed``.
INFRA_SALAD_CUSTODY_UNEXPLAINED = "infra_salad_custody_unexplained"
MAX_CUSTODY_RESUBMITS = 2

# Transient Salad infrastructure classes the runner retries through ``_placement_failure``
# (one ``retry.infra_retries`` each; with none left, the class/profile fallback decides and the
# attempt fails permanently under the same class, never ``salad_not_passed``).
PLACEMENT_RETRY_CLASSES = frozenset(
    {
        INFRA_SALAD_REALLOCATED,
        INFRA_SALAD_PROVISIONING_OVERRUN,
        INFRA_SALAD_GUARDIAN_UNAVAILABLE,
        INFRA_SALAD_PROVIDER_READ_UNAVAILABLE,
        INFRA_SALAD_SAFETY_STOP,
        INFRA_SALAD_RECONCILED_NO_OUTPUT,
        INFRA_SALAD_EXECUTOR_LOST,
        INFRA_SALAD_PROVIDER_READ_FAILED,
        INFRA_SALAD_GUARDIAN_LATE,
        INFRA_SALAD_CUSTODY_UNAVAILABLE,
        INFRA_SALAD_CUSTODY_UNEXPLAINED,
        INFRA_SALAD_NEVER_ALLOCATED,
        INFRA_SALAD_STOPPED_NO_OUTPUT,
        INFRA_SALAD_START_SILENT,
    }
)


def safety_stop_cause(final: object) -> str | None:
    """The recorded guardian final's safety-plane stop cause when it is in the closed table."""
    cause = final.get("safety_stop_cause") if type(final) is dict else None
    return cause if cause in SAFETY_STOP_CAUSES else None


def provisioning_overrun(route_deadline: object) -> bool:
    """True for the guardian's route-limit record of a run that never got going (see above)."""
    return (
        type(route_deadline) is dict
        and route_deadline.get("limit") == "route_deadline"
        and type(route_deadline.get("running_seconds")) is int
        and 0 <= route_deadline["running_seconds"] <= PROVISIONING_OVERRUN_RUNNING_SECONDS
        and route_deadline.get("custody_work_begun") is False
    )


def start_silent_record(final: object) -> dict | None:
    """The recorded guardian final's ``start_silent`` record (ADR 0299), closed and
    uncontradicted: exactly its four keys, the first stop cause ``start_silent`` when the cause
    was kept, and no record of a run that got going (route-deadline, allocation-timeout,
    start-failure, container log, retained output). Anything else is None."""
    if type(final) is not dict:
        return None
    record = final.get("start_silent")
    if (
        type(record) is not dict
        or set(record) != _START_SILENT_KEYS
        or type(record["elapsed_seconds"]) is not int
        or type(record["deadline_seconds"]) is not int
        or not 0 < record["deadline_seconds"] <= record["elapsed_seconds"]
        or type(record["instance_seen"]) is not bool
        or type(record["first_running"]) is not bool
    ):
        return None
    if final.get("stop_cause") not in (None, START_SILENT_CAUSE):
        return None
    if any(
        final.get(key) is not None
        for key in (
            "route_deadline",
            "allocation_timeout",
            "start_failure",
            "container_log",
            "retained_before_move",
        )
    ):
        return None
    return record


def receipt_nothing_ran(receipt: object) -> bool:
    """The live receipt positively says no custody work began, no output was kept and no exit
    code was recorded. Unknown (a missing receipt or key) is False: today's class keeps it.

    A Salad live receipt carries a recorded non-zero exit as ``guardian_container_exit``
    (``salad_exit_watch.container_exit_receipt``); any value under that key, even a malformed
    one, means something may have run (fail closed). ``exit_code`` and ``workload_exit_code``
    are checked as well (stricter, harmless when absent)."""
    return (
        type(receipt) is dict
        and receipt.get("custody_work_begun") is False
        and not receipt.get("outputs")
        and not receipt.get("output_bytes")
        and "guardian_container_exit" not in receipt
        and receipt.get("exit_code") is None
        and receipt.get("workload_exit_code") is None
    )


# ADR 0303: the guardian's budget stop. Alone it never says whether a run overspent or a slow
# start ate the hold; only together with ``guardian_nothing_after_claim`` is it a slow start.
COST_CAP_CAUSE = "cost_cap"


def _events_show_no_exit(record: object) -> bool:
    """A closed events record with no non-zero exit code and no ``instance_exited``.

    A missing record is False (fail closed): the guardian makes its one post-stop events read
    for every group stopped for a cause other than retained output, so no record means the read
    failed or has not landed, and an exit may have happened before it (unknown is False). A
    malformed record, or a read that could not be made or hit the log quota (``unavailable``,
    ``log_quota_exhausted``), is False as well: only ``read`` or ``empty`` (the query answered)
    is evidence."""
    from .salad_events import closed_record

    events = closed_record(record)
    return (
        events is not None
        and events["outcome"] in ("read", "empty")
        and not [code for code in events["exit_codes"] if code != 0]
        and "instance_exited" not in events["events"]
    )


def guardian_nothing_after_claim(final: object, receipt: object) -> bool:
    """ADR 0303: the guardian's own records positively show that nothing ran after the claim.

    All of: the recorded final's frame is closed (``stopped``/``reconciled``); the live receipt
    (whose ``custody_work_begun`` is the guardian's status) says no custody work began, no output
    and no exit (``receipt_nothing_ran``); the final records no workload exit code, no output
    retained, no container log (read only after an exit), no ``retained_before_move``, no
    ``start_failure`` and no events read showing an exit; and its first stop cause is not the
    workload's own (``workload_failed:*``). Container log text is never read. Unknown is False."""
    if type(final) is not dict or final.get("status") not in ("stopped", "reconciled"):
        return False
    if not receipt_nothing_ran(receipt):
        return False
    if final.get("workload_exit_code") is not None or final.get("output_retained") is True:
        return False
    if any(
        final.get(key) is not None
        for key in ("container_log", "retained_before_move", "start_failure")
    ):
        return False
    cause = final.get("stop_cause") or final.get("reason")
    if type(cause) is str and cause.startswith("workload_failed"):
        return False
    return _events_show_no_exit(final.get("start_events"))


def cost_cap_before_first_call(final: object, receipt: object) -> bool:
    """ADR 0303: the guardian's first stop cause is its budget stop (``cost_cap``) on a run whose
    records positively show nothing ran (``guardian_nothing_after_claim``): a slow start, classed
    as ``infra_salad_provisioning_overrun``. Classification only; settlement is unchanged."""
    cause = (final.get("stop_cause") or final.get("reason")) if type(final) is dict else None
    return cause == COST_CAP_CAUSE and guardian_nothing_after_claim(final, receipt)


def stalled_before_first_call(route_deadline: object) -> bool:
    """ADR 0299 widening of ``provisioning_overrun`` for classification only: the guardian's
    route-limit record says no custody work began (positive False), whatever its ``limit``
    and ``running_seconds`` say (an old guardian, or a run limit shorter than the first-call
    deadline). Settlement keeps reading the narrow ``provisioning_overrun``."""
    return (
        type(route_deadline) is dict
        and route_deadline.get("limit") in ("route_deadline", "running_cap")
        and type(route_deadline.get("running_seconds")) is int
        and route_deadline["running_seconds"] >= 0
        and route_deadline.get("custody_work_begun") is False
    )


def deadline_stop_before_first_call(final: object, receipt: object) -> bool:
    """ADR 0315: a ``deadline`` stop (route limit or running cap) of a placed machine that never
    made its first custody call, read from the guardian's own records only.

    ``stalled_before_first_call`` needs the "no custody work" word inside the guardian's
    route-limit record; a final whose record lacks it (the guardian's custody adapter could not
    answer at the instant it projected the final) fell through to the permanent
    ``salad_not_passed`` even though the guardian's own status, copied into the live receipt,
    said ``custody_work_begun: false``. Either word now counts, with every other fact still
    positive: the first stop cause is ``deadline`` (or unrecorded), the route-limit record is
    present (an instance was seen), ``receipt_nothing_ran`` holds, and the final records no
    container log (read only after an exit), workload exit code, output retained, retained
    output before a move or start-failure loop, and no events read showing an exit. A route
    record that says custody work began (``custody_work_begun`` anything but False when
    present) is a contradiction and keeps today's class."""
    if type(final) is not dict or final.get("stop_cause") not in (None, "deadline"):
        return False
    cut = final.get("route_deadline")
    if (
        type(cut) is not dict
        or cut.get("limit") not in ("route_deadline", "running_cap")
        or type(cut.get("running_seconds")) is not int
        or cut["running_seconds"] < 0
    ):
        return False
    if "custody_work_begun" in cut and cut["custody_work_begun"] is not False:
        return False
    if not receipt_nothing_ran(receipt):
        return False
    if final.get("workload_exit_code") is not None or final.get("output_retained") is True:
        return False
    if any(
        final.get(key) is not None
        for key in ("container_log", "retained_before_move", "start_failure")
    ):
        return False
    events = final.get("start_events")
    if events is None:
        return True
    from .salad_events import closed_record

    closed = closed_record(events)
    return (
        closed is not None
        and not [code for code in closed["exit_codes"] if code != 0]
        and "instance_exited" not in closed["events"]
    )


# Outcomes of the guardian's one post-stop events read that read nothing at all: the query
# answered with no entries, could not be made, or hit the provider's log quota (each recorded
# through ``salad_events.empty_record``). ``read`` is never one of them, even with no events.
EVENTS_NOTHING_READ = frozenset({"empty", "unavailable", "log_quota_exhausted"})
_EVENTS_KEYS = frozenset({"outcome", "events", "exit_codes", "machines"})


def events_contradict_never_allocated(record: object) -> bool:
    """True when the recorded post-stop events read contradicts the ADR 0225 marker.

    No record contradicts nothing. A record contradicts unless it is exactly the closed shape
    (``salad_events.closed_record``, no other key), its outcome read nothing
    (``EVENTS_NOTHING_READ``) and it shows nothing: no event name, no exit code, zero machines.
    The read is never proof that nothing was placed (a read of zero machines has been seen with
    custody begun); it only stops being a veto, and the guardian's own database evidence behind
    the marker stays the gate."""
    from .salad_events import closed_record

    if record is None:
        return False
    if type(record) is not dict or set(record) != _EVENTS_KEYS or closed_record(record) is None:
        return True
    return not (
        record["outcome"] in EVENTS_NOTHING_READ
        and record["events"] == []
        and record["exit_codes"] == []
        and record["machines"] == 0
    )


def never_allocated_marked(final: object) -> bool:
    """The recorded guardian final carries the ADR 0225 ``never_allocated`` marker, closed and
    uncontradicted: status ``stopped`` or ``reconciled``, no route-deadline, allocation-timeout
    or start-failure record (each has its own class), and no events read that shows anything
    (``events_contradict_never_allocated``). The one predicate classification and settlement
    both read, so they cannot drift. Anything unreadable is False."""
    return (
        type(final) is dict
        and final.get("never_allocated") is True
        and final.get("status") in ("stopped", "reconciled")
        and final.get("route_deadline") is None
        and final.get("allocation_timeout") is None
        and final.get("start_failure") is None
        and not events_contradict_never_allocated(final.get("start_events"))
    )


# The shape of a guardian stop cause control keeps on its recorded final (``stop_cause``): one
# lower-case token, optionally ``:`` and one closed sub-token (``workload_failed:<reason>``).
# Anything else is left out, never stored (the final is still recorded without it).
_STOP_CAUSE = re.compile(r"^[a-z][a-z0-9_]{0,47}(:[a-z][a-z0-9_]{0,31})?$")
STOP_CAUSE_PATTERN = _STOP_CAUSE.pattern


def closed_stop_cause(value: object) -> str | None:
    """``value`` when it is a well-formed guardian stop-cause token, else None."""
    return value if type(value) is str and _STOP_CAUSE.match(value) else None


def is_infra_class(failure_class: object) -> bool:
    """True for a failure class that counts against ``retry.infra_retries``."""
    text = str(failure_class or "")
    return text.startswith(INFRA_PREFIX) or text == SALAD_INTERRUPTED


def reallocation_attempts(attempts: Sequence[Mapping[str, Any]]) -> int:
    """Attempts of a stage that ended on a startup failure before custody began (a pre-custody
    reallocation, or an exit before custody, ADR 0300)."""
    return sum(1 for a in attempts if (a["failure_class"] or "") in STARTUP_POOL_CLASSES)


def infra_attempts(attempts: Sequence[Mapping[str, Any]]) -> int:
    """Attempts of a stage that spent ``retry.infra_retries``: an infrastructure reason, except
    the startup-pool classes (ADR 0300), which spend the startup pool instead."""
    return sum(
        1
        for a in attempts
        if is_infra_class(a["failure_class"])
        and (a["failure_class"] or "") not in STARTUP_POOL_CLASSES
    )


def resource_limit_stop(
    metrics: Sequence[str], measurements_json: str | None
) -> tuple[str, float] | None:
    """The first declared stop metric whose recorded value is above zero, else ``None``.

    Only a value the platform measured counts: a metric with no recorded value, a non-number
    or zero is not a stop."""
    if not metrics or not measurements_json:
        return None
    import json

    recorded = {
        item.get("name"): item.get("value")
        for item in json.loads(measurements_json)
        if isinstance(item, dict)
    }
    for name in metrics:
        value = recorded.get(name)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return name, float(value)
    return None


def in_place_verdict(
    attempts: Sequence[Mapping[str, Any]],
    *,
    infra_retries: int,
    startup_pool: int = 0,
    infra_exit_codes: Sequence[int] = (),
    holdout_released: bool = False,
) -> str | None:
    """What the infrastructure pools say about a stage whose newest attempt failed.

    ``attempts`` are the stage's, oldest first. A closed code of ``campaign_held_reason``, or
    ``None`` when these pools do not decide: the newest attempt did not fail, or its
    infrastructure class has a bound of its own (a run never started, for example). A
    ``failed_transient`` attempt was admitted to its pool by the runner when it was classified,
    so it is itself counted in the attempts used."""
    from .campaign_failure_origin import failure_origin

    if not attempts:
        return None
    latest = attempts[-1]
    status, failure_class = latest["status"], latest["failure_class"]
    if status not in {"failed_transient", "failed_permanent"}:
        return None
    used = infra_attempts(attempts)
    if failure_origin(failure_class, latest) != "infrastructure":
        # A kill past the bound keeps its exit class (ADR 0058): the pool ended it.
        killed = (
            failure_class == "undeclared_exit_code"
            and latest.get("exit_code") in infra_exit_codes
            and 0 < infra_retries <= used
        )
        return INFRA_RETRIES_EXHAUSTED if killed else NOT_INFRASTRUCTURE
    if holdout_released:
        return HOLDOUT_RELEASED
    if failure_class in STARTUP_POOL_CLASSES:
        room = reallocation_attempts(attempts) <= startup_pool
    elif is_infra_class(failure_class):
        room = used <= infra_retries
    else:
        return None
    return IN_PLACE_RETRY if room and status == "failed_transient" else INFRA_RETRIES_EXHAUSTED


_ENDED_CAMPAIGN = frozenset({"succeeded", "stopped", "failed", "cancelled"})
# Nothing starts in these until a person (or, when blocked, late evidence) moves the campaign on.
_HELD_CAMPAIGN = frozenset({"blocked", "paused_delegation_lapsed"})
_ENDED_STAGE = frozenset(
    {"succeeded", "failed", "refused_budget", "blocked_unknown", "cancelled", "skipped"}
)
_LIVE_ATTEMPT = frozenset(
    {"reserved", "granted", "admitted", "running", "exited", "collected", "resolved", "measured"}
)


def view_retries(view: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each stage's in-place retry state, read from a campaign view (``get_campaign``).

    ``state``: ``eligible`` (the runner owes the stage its next attempt), ``active`` (that attempt
    is under way) or ``none`` (the newest attempt failed and is not retried by these pools), with
    the verdict's ``retry_code``. A stage with nothing to say is left out, and so is a retry that
    cannot start: the campaign is blocked or paused (a lapsed delegation, or ``paused``: a
    person's or an agent's pause, ADR 0061). It is reported again once the campaign moves on."""

    def rows(name: str) -> list[Mapping[str, Any]]:
        found = view.get(name)
        return [r for r in found if isinstance(r, Mapping)] if isinstance(found, list) else []

    policies = {p.get("stage_key"): p for p in rows("infra_retry_policy")}
    released = {
        c.get("stage_key")
        for c in rows("holdout_claims")
        if c.get("released_at") or c.get("status") in {"scored", "spent"}
    }
    status = view.get("status")
    held = status in _HELD_CAMPAIGN or view.get("paused") is True
    found = []
    for stage in rows("stages"):
        key = stage.get("stage_key")
        policy = policies.get(key)
        attempts = [
            {"status": None, "failure_class": None, **a}
            for a in rows("attempts")
            if a.get("stage_key") == key
        ]
        if policy is None or not attempts:
            continue
        active = len(attempts) > 1 and attempts[-1]["status"] in _LIVE_ATTEMPT
        code = in_place_verdict(
            attempts[:-1] if active else attempts,
            infra_retries=policy.get("infra_retries") or 0,
            startup_pool=(policy.get("max_reallocation_retries") or 0)
            + (policy.get("startup_retries") or 0),
            infra_exit_codes=policy.get("infra_exit_codes") or (),
            holdout_released=key in released,
        )
        if code is None or (active and code != IN_PLACE_RETRY):
            continue
        state = "active" if active else "eligible" if code == IN_PLACE_RETRY else "none"
        # Not launched yet: the attempt is still owed, or only reserved.
        waiting = state == "eligible" or attempts[-1]["status"] == "reserved"
        if state != "none" and (
            status in _ENDED_CAMPAIGN
            or stage.get("status") in _ENDED_STAGE
            or (state == "eligible" and status in {"stopping", "cancel_requested"})
            or (held and waiting)
        ):
            continue  # nothing more will run, or not until the campaign is moved on
        found.append(
            {
                "stage_key": key,
                "state": state,
                "retry_code": code,
                "infra_retries_used": infra_attempts(attempts),
                "infra_retries_max": policy.get("infra_retries") or 0,
            }
        )
    return found
