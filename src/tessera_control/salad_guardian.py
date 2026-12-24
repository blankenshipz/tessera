"""Stop-only independent service core, with no create/start capability.

Deploy under a separate supervisor, private state and provider read/stop identity;
do not host in control/proxy/workload. Callbacks are server-owned authenticated
provider adapters, never request-supplied claims. A provider terminal observation
plus sealed external custody proves only this bounded provider/custody boundary:
node-local no-continued-writes and final billing remain explicitly unknown.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .salad_custody import (
    CustodyBinding,
    SaladCustody,
    private_database,
    refuse_newer_schema,
)
from .salad_events import closed_record

# ``PRAGMA user_version`` of the guardian database. 0 is a database written before it was
# stamped; its additive columns are filled in on open. Raise it with a schema change an older
# build could not read.
GUARDIAN_SCHEMA_VERSION = 1

# Guardian event kind prefix recording why a tick first decided to stop.
STOP_CAUSE_PREFIX = "stop_cause:"
# Closed causes of a stop the safety service (not this guardian's own tick) started; the first
# cause of an operation's stop is kept, in the transaction that first set ``stopping``.
CONTROL_CANCEL_CAUSE = "control_cancel"  # control (the trusted server) asked for the stop
GUARDIAN_RESTART_CAUSE = "guardian_restart"  # every open frame is stop-only after a restart
STOP_ONLY_RECOVERY_CAUSE = "stop_only_recovery"  # recovery the service set with no other cause
# The service could not read its own aggregate accounting (``_committed`` raised): every frame
# that may bill is fenced, fail-closed, but the cap was never shown breached (not ``total_cap``).
ACCOUNTING_UNAVAILABLE_CAUSE = "accounting_unavailable"
SERVICE_STOP_CAUSES = frozenset(
    {
        "heartbeat_silence",  # no control heartbeat within the service bound (ADR 0238)
        "deadline",  # the service's stop deadline (route deadline or running cap) passed
        "clock_uncertain",  # the service clock read before the last heartbeat
        "rate_unknown",  # the published rate could not be read fresh or changed
        "cost_cap",  # the frame's worst-case exposure passed its approved cost cap
        "total_cap",  # the aggregate cap over every frame was breached
        ACCOUNTING_UNAVAILABLE_CAUSE,  # the aggregate accounting could not be read
        "loop_frame_failed",  # the frame's loop pass raised and it was failed closed
        "container_exited_nonzero",  # the container process exited non-zero (salad_exit_watch)
        GUARDIAN_RESTART_CAUSE,
        CONTROL_CANCEL_CAUSE,
        STOP_ONLY_RECOVERY_CAUSE,
    }
)
# The workload reported its own failure (POST /v1/workload/failed): the stop cause is
# ``workload_failed:<closed reason>`` and the child's exit code is kept beside it.
WORKLOAD_FAILED_REASON = "workload_failed"
WORKLOAD_EXIT_PREFIX = "workload_exit:"
# No instance allocated within the allocation deadline (armed -> first allocation or running
# instant): the group is cancelled through the ordinary stop path and the record below is kept.
ALLOCATION_TIMEOUT_REASON = "allocation_timeout"
ALLOCATION_TIMEOUT_PREFIX = "allocation_timeout:"
# The first stop causes (None: the provider ended the group, no stop of the guardian's own) under
# which a closed frame that never showed a machine is reported ``never_allocated`` (ADR 0225).
# Never ``allocation_changed``: the provider reported an allocation, so the reallocation rules
# (ADR 0179, ADR 0221) decide, not a never-placed group.
NEVER_ALLOCATED_CAUSES = frozenset({None, "deadline"})
MIN_ALLOCATION_SECONDS, MAX_ALLOCATION_SECONDS = 60, 3600
DEFAULT_ALLOCATION_SECONDS = 600
# Provisioning bound, counted from arming (the guardian arms the exact group before its start):
# a group that has never shown a placed machine, never been seen running and never begun any
# custody by then is cancelled as ``allocation_timeout`` too. Unlike the allocation deadline it
# needs no read that says the group started or how many instances it lists, so a provider that
# keeps a started group ``pending_change`` or omits its counts cannot hold a never-placed group
# to the route deadline. A machine that was assigned (a slow image pull) latches the allocation
# evidence and is never cut by this bound. None turns it off.
MIN_PROVISIONING_SECONDS, MAX_PROVISIONING_SECONDS = 120, 7200
# A start-failure loop before custody (ADR 0193 point 2, amended): the provider keeps assigning
# a machine and the container keeps dying before it can call in, so the group never reaches
# custody and neither the allocation deadline (a machine was assigned) nor a rebind (the
# placement never binds before a run) ends it. Distinct machines seen while no custody has
# begun are persisted; at START_FAILURE_MACHINES the group is stopped. Three: one or two
# failing nodes are ordinary node trouble (Salad itself moves a failed start to another node
# and backs off), three distinct nodes failing before the first call-in is the image or its
# command. One machine that stays downloading or creating is a slow pull and never counts.
START_FAILURE_REASON = "start_failure_suspected"
# ADR 0299: first-call deadline. A machine was assigned (the first exact, fresh read that showed
# one, persisted as ``instance_seen_at``) but the workload never began custody work (no
# begin-once, no input served or requested, no output requested or written) by this many
# seconds after it: the group is stopped through the ordinary stop path with the first stop
# cause ``start_silent`` and the record below is kept. It only adds an earlier stop; it never
# extends a run or lifts a limit. None (a direct embedding's default) turns it off.
START_SILENT_REASON = "start_silent"
START_SILENT_PREFIX = "start_silent:"
MIN_FIRST_CALL_SECONDS, MAX_FIRST_CALL_SECONDS = 300, 3600
DEFAULT_FIRST_CALL_SECONDS = 900
START_FAILURE_PREFIX = "start_failure:"
DEFAULT_START_FAILURE_MACHINES = 3
MIN_START_FAILURE_MACHINES, MAX_START_FAILURE_MACHINES = 2, 10
# One system-events read per operation: the attempt is claimed before the request is sent, so
# a crash or a failed read never repeats it (Salad limits log queries per day).
START_EVENTS_ATTEMPT = "start_events_attempt"
START_EVENTS_PREFIX = "start_events:"
# The one container-log read after a recorded non-zero exit (salad_container_log): its durable
# claim, and its bounded, sanitized, untrusted-marked result.
CONTAINER_LOG_ATTEMPT = "container_log_attempt"
CONTAINER_LOG_PREFIX = "container_log:"
OUTPUT_RETAINED_REASON = "output_retained"
OUTPUT_RETAINED_MARK = "output_retained_mark"
RECONCILE_OPERATOR = "operator_reconciled_exact_group_stopped"
RECONCILE_PROVIDER = "provider_confirmed_exact_group_stopped"
# ADR 0238 (sent-create rule): the reconciled reason of an operator's lost-create attestation
# over a partial group list for a frame that answered ``ready`` (a create may have been sent and
# billed). Never an absence: the frame verdict is ``reconciled``, the guardian keeps its hold
# committed, and control settles such an attempt at its hold or refuses, never at 0 cents.
REASON_OPERATOR_LOST_CREATE_HELD = "operator_lost_create_held"
# ADR 0288: the reconciled reason of the guardian's own close of a never-bound recovering frame
# whose absence it could not prove (reads failing or the group list partial, never a group seen)
# for its whole unconfirmed clock and past route deadline + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS.
# Never an absence: like the operator's held attestation, the hold stays committed and control
# settles the attempt at its hold or refuses, never at 0 cents.
REASON_UNCONFIRMED_DEADLINE_HELD = "unconfirmed_deadline_held"
# Every reconciled reason that carries the never-0-cent marker.
HELD_REASONS = frozenset({REASON_OPERATOR_LOST_CREATE_HELD, REASON_UNCONFIRMED_DEADLINE_HELD})
# reason -> guardian event kind
RECONCILE_REASONS = {
    RECONCILE_OPERATOR: "operator_reconciled",
    RECONCILE_PROVIDER: "provider_confirmed_stop",
}
# An allocation change seen before any instance ran and before any custody began (no input
# fetched, no output written) is benign: the assignment is re-bound and the guardian keeps
# waiting. The event kind carries the old and new allocation as JSON after the prefix.
PRESTART_REBIND_PREFIX = "prestart_reallocation:"
PRESTART_REBIND_REASON = "prestart_reallocation"
DEFAULT_MAX_PRESTART_REBINDS = 3
MAX_PRESTART_REBINDS_LIMIT = 10
_REBIND_ID_CAP = 96

# A provider read that fails while the route is pre-start and unallocated (nothing ran,
# no custody began, no billable instance placed: 0c) is retried across polls instead of
# stopping the run at the first failure. Each attempt is one event whose kind carries a
# closed JSON detail after this prefix; the window closes after the profile's deadline.
PRESTART_READ_RETRY_PREFIX = "prestart_read_retry:"
# Overall window, not a per-request timeout: each read has its own short transport deadline
# (salad_http.READ_DEADLINE_SECONDS) and idempotent reads are retried inside this window. Salad
# can answer slowly for minutes while a new group is placed; a $0 pre-start wait is cheap.
DEFAULT_PRESTART_READ_DEADLINE_SECONDS = 300.0
MAX_PRESTART_READ_DEADLINE_SECONDS = 600.0
# Seconds before the next poll after the n-th consecutive failed read (bounded backoff).
PRESTART_READ_BACKOFF_SECONDS = (5.0, 10.0, 15.0)
# After the run began (custody started, an allocation bound, or the instance seen running) a
# transient read failure is retried at the next poll too, but bounded: only within
# POSTSTART_READ_WINDOW_SECONDS of the first consecutive failure, and at most
# POSTSTART_READ_RETRY_LIMIT consecutive failures (the last one stops). The window equals the
# safety service's UNSEEN_RUN_GAP_SECONDS (asserted there), the margin every admission already
# adds to billed time, so the spend caps are unchanged. The limit is one failure per poll at
# the fastest poll pace (5 s) over the whole window plus the stopping one, so the window, not
# the count, is what ends a brief provider brown-out (ADR 0204; ADR 0181 had 3 in 45 s). The
# assignment's deadline, heartbeat and stop clocks are not extended: a retry is only taken
# while the guardian is not already stopping.
POSTSTART_READ_RETRY_PREFIX = "poststart_read_retry:"
POSTSTART_READ_WINDOW_SECONDS = 60.0
POSTSTART_READ_MIN_POLL_SECONDS = 5.0
POSTSTART_READ_RETRY_LIMIT = (
    int(POSTSTART_READ_WINDOW_SECONDS // POSTSTART_READ_MIN_POLL_SECONDS) + 1
)  # 13
# Allowlist of transient read failure reasons worth retrying while unallocated. Every other
# reason (identity_mismatch, group_not_found, group_gone, provider_identity_changed,
# reallocation_uncertain, credential_rejected, admission_denied, redirect_denied,
# organization_invalid, anything new) is deterministic or may mean a billable instance is
# visible: it stops at once instead of burning the deadline. Readers get the reason through
# an optional ``reason`` attribute on the raised error (absent: the generic provider_unknown,
# an unlabeled failure), never by parsing text.
TRANSIENT_READ_REASONS = frozenset(
    {"provider_unavailable", "malformed_response", "timeout", "provider_unknown"}
)
# identity_mismatch on one of these field names is a known provider normalization and may
# be retried like any transient read. Empty: no normalization is accepted by the guardian;
# a mismatch on any other (or unnamed) field stops immediately. Fields come from the
# optional ``field`` attribute on the raised error.
RETRYABLE_MISMATCH_FIELDS: frozenset[str] = frozenset()
MAX_SHOWN_READ_RETRIES = 10
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _token(value):
    return value if type(value) is str and _TOKEN.fullmatch(value) else None


def read_failure_detail(error) -> tuple[str, str | None]:
    """Closed (reason, field) of a failed provider read, read defensively.

    ``reason`` and ``field`` are optional attributes of the raised error (the transport's
    closed failure reason and the NAME, never a value, of a mismatching field); without
    them the reason is the generic ``timeout`` or ``provider_unknown``.
    """
    if isinstance(error, TimeoutError):
        return "timeout", None
    return (
        _token(getattr(error, "reason", None)) or _token(str(error)) or "provider_unknown",
        _token(getattr(error, "field", None)),
    )


def is_deterministic_read_failure(error) -> bool:
    """True for a read failure that retrying cannot fix (reason not in TRANSIENT_READ_REASONS)."""
    reason, field = read_failure_detail(error)
    if reason == "identity_mismatch" and field in RETRYABLE_MISMATCH_FIELDS:
        return False
    return reason not in TRANSIENT_READ_REASONS


def is_transient_read_failure(error) -> bool:
    """A timeout or a provider_unknown read that is not deterministic."""
    if isinstance(error, TimeoutError):
        return True
    return isinstance(error, ValueError) and (
        str(error) == "provider_unknown" and not is_deterministic_read_failure(error)
    )


@dataclass(frozen=True)
class GuardianAssignment:
    binding: CustodyBinding
    organization: str
    provider_project: str
    group_id: str
    group_name: str
    allocation_id: str
    image_digest: str
    deadline: float
    heartbeat_seconds: float = 30
    poll_seconds: float = 5
    stop_retry_seconds: float = 30
    # Billed-time bound: Salad bills only while an instance runs. When set, the
    # run is also stopped at first-seen-running + running_seconds; ``deadline``
    # stays the outer (provisioning/route) bound and is the only bound while
    # the instance has never been seen running.
    running_seconds: float | None = None

    def effective_deadline(self, first_running):
        if self.running_seconds is None or first_running is None:
            return self.deadline
        return min(self.deadline, first_running + self.running_seconds)

    def serialized(self):
        self.binding.key()
        if any(
            not isinstance(v, str) or not v or len(v) > 256
            for v in (
                self.organization,
                self.provider_project,
                self.group_id,
                self.group_name,
                self.allocation_id,
                self.image_digest,
            )
        ):
            raise ValueError("invalid_identity")
        if any(
            not math.isfinite(v) or v <= 0
            for v in (
                self.deadline,
                self.heartbeat_seconds,
                self.poll_seconds,
                self.stop_retry_seconds,
            )
        ):
            raise ValueError("invalid_deadline")
        if self.running_seconds is not None and (
            type(self.running_seconds) not in {int, float}
            or not math.isfinite(self.running_seconds)
            or self.running_seconds <= 0
        ):
            raise ValueError("invalid_deadline")
        data = asdict(self)
        if self.running_seconds is None:
            del data["running_seconds"]  # keep pre-existing stored assignments stable
        return json.dumps(data, sort_keys=True)


ALLOCATION_CHANGE_DETAIL_PREFIX = "allocation_change_detail:"


def _identity_digest(value):
    return None if value is None else hashlib.sha256(str(value).encode()).hexdigest()[:12]


def _split_digests(allocation):
    """Digests of an ``instance:machine`` identity's two halves, the same way the safety
    service digests them on its ``allocation_read`` events, so both records of one read match
    (review N2). ``unallocated`` or anything without both halves digests as a whole."""
    text = None if allocation is None else str(allocation)
    if text is None or ":" not in text:
        return {"instance": _identity_digest(text), "machine": None}
    instance, machine = text.split(":", 1)
    return {"instance": _identity_digest(instance), "machine": _identity_digest(machine)}


def _change_detail(o, bound):
    """The closed detail of an ``allocation_changed`` decision (ADR 0226): digests of the bound
    and read identities (never raw ids, digested as the safety service does), the read's
    state, instance count and machine count, and the safety service's basis."""
    return {
        "bound": _split_digests(bound),
        "read": _split_digests(o.allocation_id),
        "state": o.state if type(o.state) is str else None,
        "instances": o.instance_count,
        "machines": None if o.machine_ids is None else len(o.machine_ids),
        "basis": o.change_basis if o.change_basis in CHANGE_BASES else None,
    }


CHANGE_BASES = frozenset(
    {"confirmed_two_reads", "allocation_read_degraded", "write_while_unconfirmed"}
)


@dataclass(frozen=True)
class ProviderObservation:
    organization: str
    project: str
    group_id: str
    group_name: str
    allocation_id: str
    image_digest: str
    state: str  # running, stopped, pending, unknown; absence is unknown
    observed_at: float
    prior_allocation_id: str | None = None  # independently retained native read, never caller input
    # Additive evidence for the allocation deadline; None means the adapter cannot say, and the
    # deadline then never fires (fail closed): how many instances the group lists (an instance
    # that is still pulling its image counts), and whether the group has been started.
    instance_count: int | None = None
    group_started: bool | None = None
    # Machines the group's listed instances are assigned to (never stored raw: the guardian
    # keeps only a truncated digest). None: the adapter cannot say, so the start-failure count
    # never advances.
    machine_ids: tuple[str, ...] | None = None
    # ADR 0226: why the safety service reports a changed identity (``confirmed_two_reads`` or
    # ``allocation_read_degraded``); None when it reports none. Recorded as the detail of an
    # ``allocation_changed`` stop, never a different reason.
    change_basis: str | None = None


# The two assignment fields that come from the composing service's configuration, not from the
# approved run: a restart under another frame count or liveness setting changes them.
_LIVENESS_FIELDS = frozenset({"heartbeat_seconds", "poll_seconds"})


def _liveness_only_change(stored: str, encoded: str) -> bool:
    """True when two serialized assignments differ in nothing but the liveness bounds. The stored
    assignment (the bounds the operation was armed under) stays in force, except that a resumed
    operation takes the slower bounds (``_slower_liveness``); an unreadable one, or any other
    difference (group, image, deadline, custody binding), is never tolerated."""
    try:
        old, new = json.loads(stored), json.loads(encoded)
        return old.keys() == new.keys() and all(
            old[name] == new[name] for name in old if name not in _LIVENESS_FIELDS
        )
    except Exception:
        return False


def _slower_liveness(stored: str, encoded: str) -> str:
    """The stored assignment with each liveness bound raised to the re-armed one when that is
    slower; never shortened, and nothing else of it changes."""
    old, new = json.loads(stored), json.loads(encoded)
    raised = {name: max(old[name], new[name]) for name in _LIVENESS_FIELDS if name in old}
    return json.dumps({**old, **raised}, sort_keys=True)


class SaladGuardian:
    def __init__(
        self,
        path: Path,
        *,
        custody: SaladCustody,
        observe: Callable[[GuardianAssignment], ProviderObservation],
        stop: Callable[[GuardianAssignment], str],
        clock=time.time,
        allocation_seconds: int | None = None,
        custody_started: Callable[[str], bool] | None = None,
        max_prestart_rebinds: int = DEFAULT_MAX_PRESTART_REBINDS,
        prestart_read_deadline_seconds: float = DEFAULT_PRESTART_READ_DEADLINE_SECONDS,
        start_failure_machines: int = DEFAULT_START_FAILURE_MACHINES,
        custody_work_started: Callable[[str], bool] | None = None,
        service_stop_cause: Callable[[str], str | None] | None = None,
        provisioning_seconds: int | None = None,
        first_call_seconds: int | None = None,
        resume_operations: frozenset[str] | set[str] = frozenset(),
    ):
        if provisioning_seconds is not None and (
            type(provisioning_seconds) is not int
            or not MIN_PROVISIONING_SECONDS <= provisioning_seconds <= MAX_PROVISIONING_SECONDS
            or (allocation_seconds is not None and provisioning_seconds < allocation_seconds)
        ):
            raise ValueError("invalid_provisioning_seconds")
        # Not part of the stored assignment either: changing it never mismatches a re-arm.
        self.provisioning_seconds = provisioning_seconds
        if first_call_seconds is not None and (
            type(first_call_seconds) is not int
            or not MIN_FIRST_CALL_SECONDS <= first_call_seconds <= MAX_FIRST_CALL_SECONDS
        ):
            raise ValueError("invalid_first_call_seconds")
        # ADR 0299: None turns the first-call deadline off (today's behaviour).
        self.first_call_seconds = first_call_seconds
        # ADR 0305: the instant a hot reload last changed the first-call deadline (None: never
        # changed in this process). A frame assigned before it counts from it: later, never
        # earlier, so a reload never cuts a frame at once.
        self.first_call_changed_at: float | None = None
        # ``service_stop_cause(operation)``: the closed cause the composing safety service
        # recorded when it put the frame into stop-only recovery (or None). Asked only when a
        # stop-only arm or a cancel is the first stop decision of an operation.
        self.service_stop_cause = service_stop_cause
        if type(start_failure_machines) is not int or not (
            start_failure_machines == 0
            or MIN_START_FAILURE_MACHINES <= start_failure_machines <= MAX_START_FAILURE_MACHINES
        ):
            raise ValueError("invalid_start_failure_machines")
        # 0 turns the start-failure detection off.
        self.start_failure_machines = start_failure_machines
        if allocation_seconds is not None and (
            type(allocation_seconds) is not int
            or not MIN_ALLOCATION_SECONDS <= allocation_seconds <= MAX_ALLOCATION_SECONDS
        ):
            raise ValueError("invalid_allocation_seconds")
        # None: no allocation deadline (only the route deadline bounds a group that is never
        # allocated). Not part of the stored assignment, so changing it never mismatches a re-arm.
        self.allocation_seconds = allocation_seconds
        if (
            type(max_prestart_rebinds) is not int
            or not 0 <= max_prestart_rebinds <= MAX_PRESTART_REBINDS_LIMIT
        ):
            raise ValueError("invalid_max_prestart_rebinds")
        if (
            type(prestart_read_deadline_seconds) not in {int, float}
            or not math.isfinite(prestart_read_deadline_seconds)
            or not 0 <= prestart_read_deadline_seconds <= MAX_PRESTART_READ_DEADLINE_SECONDS
        ):
            raise ValueError("invalid_prestart_read_deadline")
        # 0 turns the cross-poll retry off: every failed read stops, as before.
        self.prestart_read_deadline_seconds = float(prestart_read_deadline_seconds)
        # ``custody_started(operation)`` is the provider adapter's answer to "has any custody
        # begun for this operation" (an input fetched, an output written, a run observed). With
        # no callable the guardian cannot know, so it never re-binds: every change stops.
        self.custody_started = custody_started
        # Narrower answer used only to count a start-failure loop: custody work proper began
        # (the workload called in, an input served, an output touched). With none, the count
        # falls back to ``custody_started``.
        self.custody_work_started = custody_work_started
        self.max_prestart_rebinds = max_prestart_rebinds
        self.db = private_database(path)
        try:
            self._lock_fd = os.open(
                str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
        except BaseException:
            self.db.close()
            raise
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            self.db.close()
            raise ValueError("guardian_already_owned") from None
        try:
            stored_version = refuse_newer_schema(
                self.db, GUARDIAN_SCHEMA_VERSION, "guardian_schema_from_newer_release"
            )
        except Exception:
            os.close(self._lock_fd)
            self.db.close()
            raise
        self.custody, self.observe, self.stop, self.clock = custody, observe, stop, clock
        try:
            self._open_state(stored_version, resume_operations)
        except BaseException:
            # The owner lock too: a leaked one would refuse this process's own startup retry
            # (``open_with_retry``) as ``guardian_already_owned``.
            self.close()
            raise

    def _open_state(self, stored_version: int, resume_operations) -> None:
        """Create or upgrade the tables, then apply the restart rule to every open operation."""
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assignments (
                operation TEXT PRIMARY KEY, assignment TEXT, heartbeat REAL,
                last_poll REAL, next_stop REAL DEFAULT 0,
                stopping INTEGER DEFAULT 0, status TEXT DEFAULT 'armed',
                reason TEXT DEFAULT 'armed', orphan INTEGER DEFAULT 0,
                allocation_uncertain INTEGER DEFAULT 0, manifest TEXT);
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY, operation TEXT, at REAL, kind TEXT);
            CREATE TABLE IF NOT EXISTS prestart_machines (
                operation TEXT, machine TEXT, at REAL, PRIMARY KEY (operation, machine));
            CREATE INDEX IF NOT EXISTS events_by_operation ON events(operation, sequence);
        """)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(assignments)")}
        if "assigned_allocation" not in columns:
            self.db.execute("ALTER TABLE assignments ADD COLUMN assigned_allocation TEXT")
        if "first_running" not in columns:
            self.db.execute("ALTER TABLE assignments ADD COLUMN first_running REAL")
        if "alloc_started_at" not in columns:
            # First poll that saw the group started (not stopped). Absolute; the allocation
            # deadline counts from here, never from arming (which precedes input delivery).
            self.db.execute("ALTER TABLE assignments ADD COLUMN alloc_started_at REAL")
        if "instance_seen" not in columns:
            # Set once, permanently, when any instance appeared in the group (even one still
            # pulling its image) or ran: the allocation deadline can never fire afterwards.
            self.db.execute("ALTER TABLE assignments ADD COLUMN instance_seen INTEGER DEFAULT 0")
        if "count_reads" not in columns:
            # ADR 0225: reads that gave a definite instance count / reads that did not. The
            # never-allocated marker needs the first and none of the second.
            self.db.execute("ALTER TABLE assignments ADD COLUMN count_reads INTEGER DEFAULT 0")
            self.db.execute("ALTER TABLE assignments ADD COLUMN count_unknown INTEGER DEFAULT 0")
        if "read_fail_since" not in columns:
            self.db.execute("ALTER TABLE assignments ADD COLUMN read_fail_since REAL")
        if "armed_at" not in columns:
            # When the assignment was first armed (before its start). The provisioning bound
            # counts from here; an assignment armed by an older build has none and never
            # triggers it.
            self.db.execute("ALTER TABLE assignments ADD COLUMN armed_at REAL")
        if "instance_seen_at" not in columns:
            # ADR 0299: when the first exact, fresh read showed a machine assigned (absolute).
            # The first-call deadline counts from here. A row latched before this column (an
            # older build, a resume) gets the first later tick's clock: later, never earlier.
            self.db.execute("ALTER TABLE assignments ADD COLUMN instance_seen_at REAL")
        if stored_version < GUARDIAN_SCHEMA_VERSION:
            # Last: an open interrupted above stays unstamped and is upgraded again.
            self.db.execute(f"PRAGMA user_version={GUARDIAN_SCHEMA_VERSION}")
        # Every process recovery is stop-only, even if a prior owner died before recording an
        # effect, except a bounded resume (ADR 0242): an operation the composing service names
        # in ``resume_operations`` (it already judged its own outage bound and in-memory state)
        # stays armed only when every rule ``tick`` checks before its read still holds now, on
        # the persisted columns alone. Nothing is renewed: no clock is moved, so a rule that
        # would have fired during the outage (heartbeat, missed poll, deadline) refuses here
        # and the operation takes the ordinary restart stop. ``resumed`` names the survivors.
        with self.db:
            restarted = [
                operation
                for (operation,) in self.db.execute(
                    "SELECT operation FROM assignments "
                    "WHERE stopping=0 AND status NOT IN ('stopped','reconciled')"
                ).fetchall()
            ]
            now = self.clock()
            resumed = frozenset(
                operation
                for operation in restarted
                if operation in resume_operations and self._resumable(operation, now)
            )
            placeholders = ",".join("?" * len(resumed))
            self.db.execute(
                "UPDATE assignments SET stopping=1,reason='guardian_restart' "
                "WHERE status NOT IN ('stopped','reconciled')"
                + (f" AND operation NOT IN ({placeholders})" if resumed else ""),
                tuple(resumed),
            )
            for operation in restarted:
                if operation not in resumed:
                    # The restart is the first stop decision of these operations only.
                    self._first_stop_cause(operation, GUARDIAN_RESTART_CAUSE)
        self.resumed = resumed
        self._close_orphaned_start_events()

    def _close_orphaned_start_events(self) -> None:
        """Start-up sweep: a claimed post-stop events read whose result was never recorded (the
        prior owner died while it was in flight or waiting for a limiter slot) is never retried,
        so record the closed ``unavailable`` outcome now. This process holds the exclusive owner
        lock, so no read of a prior owner can still record. Idempotent: an attempt that already
        has a result is skipped, so the first result recorded stays the only one.

        The events table is never pruned and has no index on ``kind``, so this is one
        pass over it (the markers ``EXCEPT`` the operations with a result) and one transaction
        for the inserts. A correlated subquery, or ``record_start_events`` per orphan, would
        scan the whole table once per claimed marker on every start."""
        from .salad_events import closed_record, empty_record

        kind = START_EVENTS_PREFIX + json.dumps(
            closed_record(empty_record("unavailable")), sort_keys=True, separators=(",", ":")
        )
        with self.db:
            orphaned = self.db.execute(
                "SELECT operation FROM events WHERE kind=? EXCEPT "
                "SELECT operation FROM events WHERE substr(kind,1,?)=?",
                (START_EVENTS_ATTEMPT, len(START_EVENTS_PREFIX), START_EVENTS_PREFIX),
            ).fetchall()
            at = self.clock()
            self.db.executemany(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                [(operation, at, kind) for (operation,) in orphaned],
            )

    def _resumable(self, operation: str, now: float) -> bool:
        """True only when an armed, never-stopped operation would pass every pre-read rule of
        ``tick`` at ``now`` (ADR 0242). Any doubt (unreadable row, a stop cause, an uncertain
        allocation, a pre-start read failure being retried) is False."""
        try:
            row = self.db.execute(
                "SELECT assignment,heartbeat,last_poll,stopping,status,allocation_uncertain,"
                "orphan,first_running,read_fail_since FROM assignments WHERE operation=?",
                (operation,),
            ).fetchone()
            if row is None or row[3] or row[4] != "armed" or row[5] or row[6] or row[8]:
                return False
            if self.db.execute(
                "SELECT 1 FROM events WHERE operation=? AND substr(kind,1,?)=? LIMIT 1",
                (operation, len(STOP_CAUSE_PREFIX), STOP_CAUSE_PREFIX),
            ).fetchone():
                return False
            data = json.loads(row[0])
            data["binding"] = CustodyBinding(**data["binding"])
            a = GuardianAssignment(**data)
            heartbeat, last_poll = float(row[1]), float(row[2])
            return (
                math.isfinite(now)
                and heartbeat <= now
                and last_poll <= now
                and now < a.effective_deadline(row[7])
                and now - heartbeat < a.heartbeat_seconds
                and now - last_poll <= a.poll_seconds * 2
            )
        except Exception:
            return False

    def close(self):
        if self._lock_fd is not None:
            self.db.close()
            os.close(self._lock_fd)
            self._lock_fd = None

    def _service_cause(self, operation: str, cause: str | None) -> str | None:
        """The explicit cause, else the composing service's recorded one (closed tokens only)."""
        if cause is None and self.service_stop_cause is not None:
            try:
                cause = self.service_stop_cause(operation)
            except Exception:
                cause = None
        return cause if cause in SERVICE_STOP_CAUSES else None

    def _first_stop_cause(self, operation: str, cause: str) -> None:
        """Inside the caller's transaction: keep ``cause`` unless a stop cause already exists."""
        if (
            self.db.execute(
                "SELECT 1 FROM events WHERE operation=? AND substr(kind,1,?)=? LIMIT 1",
                (operation, len(STOP_CAUSE_PREFIX), STOP_CAUSE_PREFIX),
            ).fetchone()
            is None
        ):
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (operation, self.clock(), STOP_CAUSE_PREFIX + cause),
            )

    def arm(self, assignment: GuardianAssignment, *, stop_only=False, cause=None):
        encoded = assignment.serialized()
        now = self.clock()
        if now >= assignment.deadline and not stop_only:
            raise ValueError("expired_assignment")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO assignments(operation,assignment,heartbeat,last_poll,"
                "armed_at) VALUES(?,?,?,?,?)",
                (assignment.binding.operation, encoded, now, now, now),
            )
            (stored,) = self.db.execute(
                "SELECT assignment FROM assignments WHERE operation=?",
                (assignment.binding.operation,),
            ).fetchone()
            if stored != encoded and not _liveness_only_change(stored, encoded):
                raise ValueError("assignment_mismatch")
            if stored != encoded and not stop_only and assignment.binding.operation in self.resumed:
                # A frame resumed under more frames is polled at the new, slower pace: judged by
                # the bounds it was armed under, a healthy pass would read as a missed poll. The
                # restart outage was already judged on the stored bounds (``_resumable``), no
                # clock moves, and the deadline and running cap stay as armed.
                self.db.execute(
                    "UPDATE assignments SET assignment=? "
                    "WHERE operation=? AND stopping=0 AND status='armed'",
                    (_slower_liveness(stored, encoded), assignment.binding.operation),
                )
            if stop_only:
                changed = self.db.execute(
                    "UPDATE assignments SET stopping=1,reason='stop_only_recovery' "
                    "WHERE operation=? AND stopping=0 AND status!='stopped'",
                    (assignment.binding.operation,),
                ).rowcount
                if changed == 1:
                    self._first_stop_cause(
                        assignment.binding.operation,
                        self._service_cause(assignment.binding.operation, cause)
                        or STOP_ONLY_RECOVERY_CAUSE,
                    )

    def heartbeat(self, operation: str):
        """Authenticated control composition only; cannot undo a stop decision."""
        with self.db:
            self.db.execute(
                "UPDATE assignments SET heartbeat=? "
                "WHERE operation=? AND stopping=0 AND status!='stopped'",
                (self.clock(), operation),
            )

    def cancel(self, operation: str, *, cause: str | None = None):
        """Start a stop. When this is the operation's first stop decision its cause is kept:
        the explicit closed cause, else the composing service's recorded one, else
        ``control_cancel``. A cancel after another stop (an output retained, a tick's own
        decision) records nothing."""
        with self.db:
            changed = self.db.execute(
                "UPDATE assignments SET stopping=1,reason='cancelled' "
                "WHERE operation=? AND stopping=0 AND status!='stopped'",
                (operation,),
            ).rowcount
            if changed == 1:
                self._first_stop_cause(
                    operation, self._service_cause(operation, cause) or CONTROL_CANCEL_CAUSE
                )

    def complete(self, operation: str):
        """Stop as soon as the single approved output is retained.

        A one-shot workload exits after upload; Salad then keeps the replica
        count by scheduling a replacement instance,
        which would be a second, unapproved allocation. Stopping on retention
        closes that window. Like cancel, this can only start a stop.
        """
        with self.db:
            changed = self.db.execute(
                "UPDATE assignments SET stopping=1,reason='output_retained' "
                "WHERE operation=? AND stopping=0 AND status!='stopped'",
                (operation,),
            ).rowcount
            if changed:
                # The reason column is overwritten once the stop seals; this is not.
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                    (operation, self.clock(), OUTPUT_RETAINED_MARK),
                )

    def fail(self, operation: str, reason: str, exit_code: int | None) -> bool:
        """The bound workload reported a failure: record the cause and stop at once.

        Only the first stop decision of an operation records a cause; a report that
        arrives after another stop (deadline, cancel, an earlier report) changes
        nothing. Like cancel, this can only start a stop. Returns whether this call
        was the one that started it."""
        with self.db:
            changed = self.db.execute(
                "UPDATE assignments SET stopping=1,reason=? "
                "WHERE operation=? AND stopping=0 AND status!='stopped'",
                (WORKLOAD_FAILED_REASON, operation),
            ).rowcount
            if changed == 1:
                now = self.clock()
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                    (operation, now, f"{STOP_CAUSE_PREFIX}{WORKLOAD_FAILED_REASON}:{reason}"),
                )
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                    (operation, now, f"{WORKLOAD_EXIT_PREFIX}{exit_code}"),
                )
        return changed == 1

    def reconcile(self, operation: str, *, reason: str = RECONCILE_OPERATOR):
        """Close the orphan exposure of an uncertain operation the provider reports stopped.

        The guardian never self-confirms termination after an allocation change
        (a provider readback cannot prove node-local writer death), so it never
        seals custody here. The provider's own read IS authoritative for what it
        runs and bills: once the service has freshly observed the exact group
        stopped with zero instances, the spend exposure is closed. The service does
        that automatically (RECONCILE_PROVIDER) or an operator does it with an
        attestation (RECONCILE_OPERATOR). The result is "reconciled", never
        "stopped": allocation uncertainty stays recorded, custody is not sealed or
        released, and no acceptance follows from it.
        """
        if reason not in RECONCILE_REASONS:
            raise ValueError("reconcile_reason")
        with self.db:
            changed = self.db.execute(
                "UPDATE assignments SET status='reconciled',orphan=0,reason=? "
                "WHERE operation=? AND stopping=1 AND status NOT IN ('stopped','reconciled')",
                (reason, operation),
            ).rowcount
            if changed != 1:
                raise ValueError("reconcile_not_applicable")
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (operation, self.clock(), RECONCILE_REASONS[reason]),
            )

    def assigned(self, operation: str) -> bool:
        """True once ``arm`` has written this operation's assignment row (ADR 0333). ``status``
        raises ``assignment_missing`` before that; this is the non-raising question."""
        return (
            self.db.execute("SELECT 1 FROM assignments WHERE operation=?", (operation,)).fetchone()
            is not None
        )

    def status(self, operation: str) -> dict:
        row = self.db.execute(
            "SELECT status,reason,orphan,allocation_uncertain,manifest "
            "FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if not row:
            raise ValueError("assignment_missing")
        cause = self.db.execute(
            "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=? "
            "ORDER BY sequence LIMIT 1",
            (operation, len(STOP_CAUSE_PREFIX), STOP_CAUSE_PREFIX),
        ).fetchone()
        result = dict(
            status=row[0],
            reason=row[1],
            stop_cause=cause[0][len(STOP_CAUSE_PREFIX) :] if cause else None,
            orphan=bool(row[2]),
            allocation_uncertain=bool(row[3]),
            manifest=json.loads(row[4]) if row[4] else None,
            cost="unknown",
            pending_exposure=True,
            node_writers="unknown",
            quarantine=True,
        )
        deadline_run = self._deadline_after_instance(operation, result["stop_cause"])
        if deadline_run is not None:
            # Additive: the route deadline cut a run after an instance was seen.
            result["route_deadline"] = deadline_run
        exit_event = self.db.execute(
            "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=? "
            "ORDER BY sequence LIMIT 1",
            (operation, len(WORKLOAD_EXIT_PREFIX), WORKLOAD_EXIT_PREFIX),
        ).fetchone()
        if exit_event is not None:
            # Additive: present only when the workload reported its own failure.
            code = exit_event[0][len(WORKLOAD_EXIT_PREFIX) :]
            result["workload_exit_code"] = None if code == "None" else int(code)
        if self.db.execute(
            "SELECT 1 FROM events WHERE operation=? AND kind=? LIMIT 1",
            (operation, OUTPUT_RETAINED_MARK),
        ).fetchone():
            # Additive: the operation's first stop decision was the retention of its output
            # (``complete``), never a failure, a cap or a deadline.
            result["output_retained"] = True
        failure = self._event_json(operation, START_FAILURE_PREFIX)
        if failure is not None and type(failure.get("machines")) is int:
            # Additive: present only for a group stopped as a suspected start-failure loop.
            result["start_failure"] = {"machines": max(0, min(failure["machines"], 100))}
        events = closed_record(self._event_json(operation, START_EVENTS_PREFIX))
        if events is not None:
            # Additive: the one system-events read of a failed start (closed tokens only).
            result["start_events"] = events
        from .salad_container_log import closed_container_log

        container_log = closed_container_log(self._event_json(operation, CONTAINER_LOG_PREFIX))
        if container_log is not None:
            # Additive: the one bounded, sanitized container-log tail after a non-zero exit.
            result["container_log"] = container_log
        timeout = self._allocation_timeout_record(operation)
        if timeout is not None:
            # Additive: present only for a group cancelled because nothing was ever allocated.
            result["allocation_timeout"] = timeout
        silent = (
            self._start_silent_record(operation)
            if result["stop_cause"] == START_SILENT_REASON
            else None
        )
        if silent is not None:
            # Additive (ADR 0299): present only for a group stopped at its first-call deadline.
            result["start_silent"] = silent
        if (
            timeout is None
            and deadline_run is None
            and row[0] in {"stopped", "reconciled"}
            and result["stop_cause"] in NEVER_ALLOCATED_CAUSES
            and self._never_ran(operation) is not None
            and self._counts_definite(operation)
        ):
            # Additive (ADR 0225): the frame is closed, ended at the route limit or by the provider
            # (no stop cause of the guardian's own), and its own database says no machine was
            # ever placed, none seen running and no custody of any kind began. Database state and
            # the adapter's positive ``custody_started is False`` only: an unknown says nothing.
            result["never_allocated"] = True
        rebinds = self._prestart_rebinds(operation)
        if rebinds:
            # Additive: absent unless an allocation was re-bound before anything started.
            result["prestart_rebinds"] = {
                "count": len(rebinds),
                "events": rebinds[-MAX_PRESTART_REBINDS_LIMIT:],
            }
        retries = self._prestart_read_retries(operation)
        if retries:
            # Additive: absent unless a pre-start read failure was retried.
            result["prestart_read_retries"] = retries
        post = self._read_retries(operation, POSTSTART_READ_RETRY_PREFIX)
        if post:
            # Additive: absent unless a read failure after the run began was retried.
            post["window_seconds"] = POSTSTART_READ_WINDOW_SECONDS
            post["limit"] = POSTSTART_READ_RETRY_LIMIT
            result["poststart_read_retries"] = post
        return result

    def _deadline_after_instance(self, operation: str, cause) -> dict | None:
        """Elapsed running seconds and the limit that fired (``running_cap`` or
        ``route_deadline``) when the deadline stop came after an instance was seen
        (never for a group that never showed one: that is an allocation timeout)."""
        if cause != "deadline":
            return None
        found = self.db.execute(
            "SELECT instance_seen,first_running,assignment FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None or not (found[0] or found[1] is not None):
            return None
        stopped = self.db.execute(
            "SELECT at FROM events WHERE operation=? AND kind=? ORDER BY sequence LIMIT 1",
            (operation, STOP_CAUSE_PREFIX + "deadline"),
        ).fetchone()
        if stopped is None:
            return None
        running = 0 if found[1] is None else max(0, int(stopped[0] - found[1]))
        # Which limit fired: the declared-run cap (first running + running_seconds) or the
        # route deadline itself. Only the latter is the route window running out.
        limit = "route_deadline"
        try:
            assigned = json.loads(found[2])
            cap = assigned.get("running_seconds")
            if found[1] is not None and cap is not None and found[1] + cap < assigned["deadline"]:
                limit = "running_cap"
        except (ValueError, KeyError, TypeError):
            limit = "unknown"
        result = {"running_seconds": running, "limit": limit}
        # Additive: only when the adapter positively says no custody work began (the workload
        # never called in, nothing was served or written). Unknown or raising says nothing.
        begun = self.custody_work_started or self.custody_started
        if begun is not None:
            try:
                if begun(operation) is False:
                    result["custody_work_begun"] = False
            except Exception:
                pass
        return result

    def _event_json(self, operation: str, prefix: str) -> dict | None:
        found = self.db.execute(
            "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=? "
            "ORDER BY sequence LIMIT 1",
            (operation, len(prefix), prefix),
        ).fetchone()
        if found is None:
            return None
        try:
            value = json.loads(found[0][len(prefix) :])
        except ValueError:
            return None
        return value if type(value) is dict else None

    def _start_failure_machines(self, operation: str, o, first_running) -> int | None:
        """Distinct machines seen before custody when that count reaches the limit, else None.

        Called on a fresh, exact, non-terminal observation while the guardian is not stopping.
        It needs the adapter to say that no custody work has begun (``custody_work_started``,
        else ``custody_started``, wired and False; one that cannot say, or raises, never
        counts), and it records machines only while that holds. A running instant does not
        disable it when the adapter's custody-work signal ignores it (the service's does): an
        instance that is seen running but never calls in is the same failed start. A container
        that restarts on the one machine stays a single machine and is not counted."""
        begun = self.custody_work_started or self.custody_started
        if (
            self.start_failure_machines <= 0
            or begun is None
            or not isinstance(o.machine_ids, tuple)
            or not o.machine_ids
        ):
            return None
        try:
            if begun(operation) is not False:
                return None
        except Exception:
            return None
        now = self.clock()
        with self.db:
            for machine in o.machine_ids:
                if type(machine) is str and machine:
                    digest = hashlib.sha256(b"machine:" + machine.encode()).hexdigest()[:16]
                    self.db.execute(
                        "INSERT OR IGNORE INTO prestart_machines(operation,machine,at) "
                        "VALUES(?,?,?)",
                        (operation, digest, now),
                    )
        count = self.db.execute(
            "SELECT count(*) FROM prestart_machines WHERE operation=?", (operation,)
        ).fetchone()[0]
        return count if count >= self.start_failure_machines else None

    def claim_start_events_read(self, operation: str) -> bool:
        """True exactly once per operation, only for a group that is stopping for a cause other
        than ``output_retained``. The claim is durable before the caller sends anything."""
        with self.db:
            row = self.db.execute(
                "SELECT stopping,status,reason FROM assignments WHERE operation=?", (operation,)
            ).fetchone()
            if not row or not row[0] or row[2] == OUTPUT_RETAINED_REASON:
                return False
            cause = self.db.execute(
                "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=? "
                "ORDER BY sequence LIMIT 1",
                (operation, len(STOP_CAUSE_PREFIX), STOP_CAUSE_PREFIX),
            ).fetchone()
            if (cause and cause[0][len(STOP_CAUSE_PREFIX) :] == OUTPUT_RETAINED_REASON) or (
                self.db.execute(
                    "SELECT 1 FROM events WHERE operation=? AND kind=?",
                    (operation, OUTPUT_RETAINED_MARK),
                ).fetchone()
            ):
                return False
            if self.db.execute(
                "SELECT 1 FROM events WHERE operation=? AND kind=?",
                (operation, START_EVENTS_ATTEMPT),
            ).fetchone():
                return False
            if self._event_json(operation, START_EVENTS_PREFIX) is not None:
                # Already recorded (the exit watch read them before it stopped the group):
                # a second query would only spend the daily log quota.
                return False
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (operation, self.clock(), START_EVENTS_ATTEMPT),
            )
            return True

    def claim_container_log_read(self, operation: str) -> bool:
        """True exactly once per operation; the claim is durable before anything is sent, so a
        restart never spends a second log query on the same group."""
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM events WHERE operation=? AND kind=?",
                (operation, CONTAINER_LOG_ATTEMPT),
            ).fetchone():
                return False
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (operation, self.clock(), CONTAINER_LOG_ATTEMPT),
            )
            return True

    def record_container_log(self, operation: str, value: dict) -> None:
        """Keep the closed container-log result (first one wins); anything not closed is dropped."""
        from .salad_container_log import closed_container_log

        closed = closed_container_log(value)
        if closed is None or self._event_json(operation, CONTAINER_LOG_PREFIX) is not None:
            return
        with self.db:
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (
                    operation,
                    self.clock(),
                    CONTAINER_LOG_PREFIX
                    + json.dumps(closed, sort_keys=True, separators=(",", ":")),
                ),
            )

    def record_start_events(self, operation: str, record: dict) -> None:
        """Keep the closed result of the one events read; anything not closed is dropped."""
        closed = closed_record(record)
        if closed is None or self._event_json(operation, START_EVENTS_PREFIX) is not None:
            return
        with self.db:
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (
                    operation,
                    self.clock(),
                    START_EVENTS_PREFIX + json.dumps(closed, sort_keys=True, separators=(",", ":")),
                ),
            )

    def _allocation_timeout_record(self, operation: str) -> dict | None:
        found = self.db.execute(
            "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=? "
            "ORDER BY sequence LIMIT 1",
            (operation, len(ALLOCATION_TIMEOUT_PREFIX), ALLOCATION_TIMEOUT_PREFIX),
        ).fetchone()
        if found is None:
            return None
        try:
            detail = json.loads(found[0][len(ALLOCATION_TIMEOUT_PREFIX) :])
            elapsed, limit = int(detail["elapsed_seconds"]), int(detail["deadline_seconds"])
        except (ValueError, KeyError, TypeError):
            return None
        return {"elapsed_seconds": elapsed, "deadline_seconds": limit}

    def _allocation_waited(
        self, operation: str, o: ProviderObservation, *, allocated: bool, first_running, now: float
    ) -> float | None:
        """Seconds the group waited for an instance when the allocation deadline has passed,
        else None. Called only on a fresh, exact observation.

        The deadline needs positive evidence of an empty group: ``instance_count == 0`` and a
        started group. Any instance in the group, even one still pulling its image, any running
        instant and any allocation disable it permanently (persisted); an adapter that cannot
        say (None) never triggers it. It counts from the first poll that saw the group started
        (persisted, absolute), never from arming. It moves no other bound.

        Why only fresh, exact reads latch ``instance_seen``: a read that is not fresh or not
        exact makes ``tick`` set ``stopping`` (``provider_unknown``) and that is persisted, so
        the guardian is already stopping and this method is never reached again for the
        operation. An instance seen only on such a read therefore cannot be followed by a
        deadline firing."""
        if self.allocation_seconds is None or o.instance_count is None or o.group_started is None:
            return None
        # Only a machine the provider assigned latches: a group-level ``running`` or an instance
        # still allocating or creating without one is not an allocation (``instance_count``
        # counts machines). ``first_running`` is not set from such a read either (see tick).
        if allocated or first_running is not None or o.instance_count > 0:
            with self.db:
                self.db.execute(
                    "UPDATE assignments SET instance_seen=1 WHERE operation=?", (operation,)
                )
            return None
        found = self.db.execute(
            "SELECT instance_seen,alloc_started_at FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None or found[0]:
            return None
        started = found[1]
        if started is None:
            if not o.group_started:
                return None
            with self.db:
                self.db.execute(
                    "UPDATE assignments SET alloc_started_at=? "
                    "WHERE operation=? AND alloc_started_at IS NULL",
                    (now, operation),
                )
            return None
        waited = now - started
        return waited if waited >= self.allocation_seconds else None

    def _allocation_expired(self, operation: str, now: float) -> float | None:
        """Seconds waited when the allocation deadline has passed without any instance ever seen
        (no instance latch, clock started, no allocation bound, never seen running); None
        otherwise. Used when a read failed, so it needs no fresh observation: the latch is only
        ever set by an exact, fresh one. It also needs the adapter to say that no custody has
        begun (``custody_started`` wired and False); one that cannot say, or raises, never fires
        it. The bound allocation and first-running instant are re-read from the database, so a
        placement written earlier in the same tick counts."""
        if self.allocation_seconds is None or self.custody_started is None:
            return None
        found = self.db.execute(
            "SELECT instance_seen,alloc_started_at,assigned_allocation,first_running "
            "FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None or found[0] or found[1] is None or found[2] or found[3] is not None:
            return None
        try:
            if self.custody_started(operation) is not False:
                return None
        except Exception:
            return None
        waited = now - found[1]
        return waited if waited >= self.allocation_seconds else None

    def _never_allocated(self, operation: str, now: float) -> float | None:
        """Seconds a started group has waited when it never showed an instance (None when the
        clock never started or an instance was ever seen)."""
        found = self.db.execute(
            "SELECT instance_seen,alloc_started_at FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None or found[0] or found[1] is None:
            return None
        return max(0.0, now - found[1])

    def _note_count(self, operation: str, o) -> None:
        """Record whether a read gave a definite instance count (ADR 0225). A read with no count
        (no instance list and incomplete group counts) says nothing about whether a machine was
        placed, so it permanently disqualifies the never-allocated marker. Never raises."""
        if not isinstance(o, ProviderObservation):
            return
        try:
            column = "count_unknown" if o.instance_count is None else "count_reads"
            with self.db:
                self.db.execute(
                    f"UPDATE assignments SET {column}=1 WHERE operation=?", (operation,)
                )
        except Exception:
            pass

    def _counts_definite(self, operation: str) -> bool:
        """At least one read gave a definite instance count and none lacked one."""
        found = self.db.execute(
            "SELECT count_reads,count_unknown FROM assignments WHERE operation=?", (operation,)
        ).fetchone()
        return found is not None and bool(found[0]) and not found[1]

    def _never_ran(self, operation: str) -> tuple[float, float] | None:
        """``(clock start, armed_at)`` when the operation never showed a placed machine (no
        instance latch), never bound an allocation, was never seen running and the adapter says
        no custody of any kind has begun; None otherwise (including an adapter that cannot say
        or raises, and an assignment armed by an older build). The clock start is the first
        poll that saw the group started, else the arming instant. Database state only: the
        latch and first-running instant are set only by exact, fresh reads, so a failed or
        unknown read can neither set nor clear this."""
        if self.custody_started is None:
            return None
        found = self.db.execute(
            "SELECT instance_seen,alloc_started_at,assigned_allocation,first_running,armed_at "
            "FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None or found[0] or found[2] or found[3] is not None or found[4] is None:
            return None
        try:
            if self.custody_started(operation) is not False:
                return None
        except Exception:
            return None
        return (found[4] if found[1] is None else found[1]), found[4]

    def _latch_assigned_at(self, operation: str, now: float) -> None:
        """Persist the first instant an exact, fresh read showed a machine assigned (ADR 0299).
        Set once; never moved."""
        with self.db:
            self.db.execute(
                "UPDATE assignments SET instance_seen_at=? "
                "WHERE operation=? AND instance_seen_at IS NULL",
                (now, operation),
            )

    def set_first_call_seconds(self, seconds: int | None, now: float) -> bool:
        """ADR 0305: change the first-call deadline in place (a hot reload). Same range as the
        constructor (ValueError otherwise). A changed value restarts the clock of every frame
        assigned before ``now`` at ``now``. Returns whether the value changed."""
        if seconds is not None and (
            type(seconds) is not int
            or not MIN_FIRST_CALL_SECONDS <= seconds <= MAX_FIRST_CALL_SECONDS
        ):
            raise ValueError("invalid_first_call_seconds")
        if seconds == self.first_call_seconds:
            return False
        self.first_call_seconds = seconds
        self.first_call_changed_at = now
        return True

    def _start_silent_expired(self, operation: str, now: float) -> dict | None:
        """The ``start_silent`` record when the first-call deadline has passed (ADR 0299): a
        machine was seen assigned at least ``first_call_seconds`` ago and the adapter positively
        says no custody work began; None otherwise (deadline off, no adapter, an adapter that
        cannot say or raises, nothing assigned yet). A row that shows an assignment but has no
        latch instant (latched by an older build or before a resume) starts its clock now."""
        if self.first_call_seconds is None or self.custody_work_started is None:
            return None
        found = self.db.execute(
            "SELECT instance_seen,assigned_allocation,first_running,instance_seen_at "
            "FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if found is None:
            return None
        assigned_at = found[3]
        if assigned_at is None:
            if found[0] or found[1] or found[2] is not None:
                self._latch_assigned_at(operation, now)
            return None
        if self.first_call_changed_at is not None:
            assigned_at = max(assigned_at, self.first_call_changed_at)
        elapsed = now - assigned_at
        if elapsed < self.first_call_seconds:
            return None
        if self.custody_work_started(operation) is not False:
            return None
        return {
            "elapsed_seconds": int(elapsed),
            "deadline_seconds": self.first_call_seconds,
            "instance_seen": bool(found[0]) or bool(found[1]),
            "first_running": found[2] is not None,
        }

    def _start_silent_record(self, operation: str) -> dict | None:
        found = self._event_json(operation, START_SILENT_PREFIX)
        if type(found) is not dict:
            return None
        try:
            record = {
                "elapsed_seconds": int(found["elapsed_seconds"]),
                "deadline_seconds": int(found["deadline_seconds"]),
                "instance_seen": found["instance_seen"] is True,
                "first_running": found["first_running"] is True,
            }
        except (KeyError, TypeError, ValueError):
            return None
        return record

    def _provisioning_expired(self, operation: str, now: float) -> float | None:
        """Seconds since arming when the provisioning bound has passed for a group that never
        ran (``_never_ran``); None otherwise or when the bound is off."""
        if self.provisioning_seconds is None:
            return None
        never = self._never_ran(operation)
        if never is None:
            return None
        waited = now - never[1]
        return waited if waited >= self.provisioning_seconds else None

    def read_retry_backoff(self, operation: str) -> float | None:
        """Seconds to wait before the next poll while a pre-start read failure is being
        retried (bounded, growing with each consecutive failure); None when none is."""
        row = self.db.execute(
            "SELECT read_fail_since,stopping FROM assignments WHERE operation=?", (operation,)
        ).fetchone()
        if not row or row[0] is None or row[1]:
            return None
        count = sum(
            self._retries_since(operation, prefix, row[0])
            for prefix in (PRESTART_READ_RETRY_PREFIX, POSTSTART_READ_RETRY_PREFIX)
        )
        if count <= 0:
            return None
        return PRESTART_READ_BACKOFF_SECONDS[min(count, len(PRESTART_READ_BACKOFF_SECONDS)) - 1]

    def _retries_since(self, operation: str, prefix: str, since: float | None) -> int:
        """Retry events with this prefix at or after ``since`` (None: all of them)."""
        return self.db.execute(
            "SELECT count(*) FROM events WHERE operation=? AND substr(kind,1,?)=? AND at>=?",
            (operation, len(prefix), prefix, -1 if since is None else since),
        ).fetchone()[0]

    def _prestart_read_retries(self, operation: str) -> dict | None:
        return self._read_retries(operation, PRESTART_READ_RETRY_PREFIX)

    def _read_retries(self, operation: str, prefix: str) -> dict | None:
        rows = self.db.execute(
            "SELECT at,kind FROM events WHERE operation=? AND substr(kind,1,?)=? ORDER BY sequence",
            (operation, len(prefix), prefix),
        ).fetchall()
        if not rows:
            return None
        attempts = []
        for at, kind in rows:
            try:
                detail = json.loads(kind[len(prefix) :])
            except ValueError:
                continue
            attempts.append(
                {
                    "at": at,
                    "reason": _token(detail.get("reason")) or "provider_unknown",
                    "field": _token(detail.get("field")),
                }
            )
        if not attempts:
            return None
        return {
            "count": len(attempts),
            "first_at": attempts[0]["at"],
            "last_at": attempts[-1]["at"],
            "last_reason": attempts[-1]["reason"],
            "last_field": attempts[-1]["field"],
            "deadline_seconds": self.prestart_read_deadline_seconds,
            "attempts": attempts[-MAX_SHOWN_READ_RETRIES:],
        }

    def _prestart_rebinds(self, operation: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT at,kind FROM events WHERE operation=? AND substr(kind,1,?)=? ORDER BY sequence",
            (operation, len(PRESTART_REBIND_PREFIX), PRESTART_REBIND_PREFIX),
        ).fetchall()
        found = []
        for at, kind in rows:
            try:
                detail = json.loads(kind[len(PRESTART_REBIND_PREFIX) :])
            except ValueError:
                continue
            found.append(
                {
                    "at": at,
                    "from": detail.get("from"),
                    "to": detail.get("to"),
                    "reason": PRESTART_REBIND_REASON,
                }
            )
        return found

    def _may_rebind(self, operation: str, first_running, stopping: bool) -> bool:
        """True when an allocation change is a benign pre-start re-allocation: nothing ran,
        no custody began, the guardian is not already stopping, and the bound is not spent."""
        if stopping or first_running is not None or self.custody_started is None:
            return False
        if self.max_prestart_rebinds <= 0:
            return False
        try:
            if self.custody_started(operation):
                return False
        except Exception:
            return False  # cannot tell: fail closed, stop as before
        return self.rebinds_left(operation) > 0

    def _may_retry_read(
        self, operation, error, first_running, allocation, stopping, fail_since, now
    ) -> str | None:
        """The event prefix to record when a failed provider read is retried at the next poll
        instead of stopping, or None to stop as before.

        Pre-start (unallocated, never seen running, adapter reports no custody begun): bounded
        by the profile's deadline from the first consecutive failure (no adapter or no answer:
        fail closed). After the run began (custody started, an allocation bound or the instance
        seen running): bounded by POSTSTART_READ_RETRY_LIMIT consecutive failures within
        POSTSTART_READ_WINDOW_SECONDS (60 s, ADR 0204) of the first. Only a transient read
        failure qualifies, and never while the guardian is already stopping, so the assignment's
        deadline, heartbeat and stop clocks are not extended and a deterministic failure
        (identity mismatch, group gone) stops at once. Charging is the safety service's own
        reservation (running window plus the unseen-run gap, which this window equals); a retry
        only delays the stop within it."""
        if stopping or not is_transient_read_failure(error):
            return None
        started = first_running is not None or allocation != "unallocated"
        if not started and self.custody_started is not None:
            try:
                started = bool(self.custody_started(operation))
            except Exception:
                return None  # cannot tell: fail closed, stop as before
        if started:
            if fail_since is not None and now - fail_since >= POSTSTART_READ_WINDOW_SECONDS:
                return None
            # Consecutive failures including this one; a first failure has no earlier retries.
            earlier = (
                0
                if fail_since is None
                else self._retries_since(operation, POSTSTART_READ_RETRY_PREFIX, fail_since)
            )
            failures = 1 + earlier
            return POSTSTART_READ_RETRY_PREFIX if failures < POSTSTART_READ_RETRY_LIMIT else None
        if self.custody_started is None or self.prestart_read_deadline_seconds <= 0:
            return None
        if fail_since is None or now - fail_since < self.prestart_read_deadline_seconds:
            return PRESTART_READ_RETRY_PREFIX
        return None

    def rebinds_left(self, operation: str) -> int:
        """How many more pre-start re-binds the bound allows for this operation."""
        used = self.db.execute(
            "SELECT count(*) FROM events WHERE operation=? AND substr(kind,1,?)=?",
            (operation, len(PRESTART_REBIND_PREFIX), PRESTART_REBIND_PREFIX),
        ).fetchone()[0]
        return max(0, self.max_prestart_rebinds - used)

    def _rebind(self, operation: str, old: str, new: str, now: float) -> None:
        """Re-bind to ``new`` without touching any clock, deadline or stop decision."""
        detail = json.dumps(
            {"from": old[:_REBIND_ID_CAP], "to": new[:_REBIND_ID_CAP]}, separators=(",", ":")
        )
        with self.db:
            self.db.execute(
                "UPDATE assignments SET assigned_allocation=? WHERE operation=?",
                (new, operation),
            )
            self.db.execute(
                "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                (operation, now, PRESTART_REBIND_PREFIX + detail),
            )

    def tick(self, operation: str) -> dict:
        row = self.db.execute(
            "SELECT assignment,heartbeat,last_poll,next_stop,stopping,status,allocation_uncertain,"
            "assigned_allocation,first_running,read_fail_since "
            "FROM assignments WHERE operation=?",
            (operation,),
        ).fetchone()
        if not row:
            raise ValueError("assignment_missing")
        data = json.loads(row[0])
        data["binding"] = CustodyBinding(**data["binding"])
        a = GuardianAssignment(**data)
        now = self.clock()
        first_running = row[8]
        if row[5] in {"stopped", "reconciled"}:
            return self.status(operation)
        reason = None
        if now < row[2] or now < row[1]:
            reason = "clock_uncertain"
        elif now >= a.effective_deadline(first_running):
            reason = "deadline"
        elif now - row[1] >= a.heartbeat_seconds:
            reason = "control_disconnect"
        elif now - row[2] > a.poll_seconds * 2:
            reason = "missed_poll"
        stopping = bool(row[4]) or reason is not None
        exact = False
        terminal = False
        uncertain = bool(row[6])
        allocation = row[7] or a.allocation_id
        stop_safe = True
        allocation_waited = None
        never_allocated = None
        start_failure = None
        fail_since = row[9]
        retry_detail = None
        retry_prefix = None
        change_detail = None
        try:
            o = self.observe(a)
            fail_since = None  # a read answered: the failure window is over
            self._note_count(operation, o)
            # Real callbacks finish after poll entry. Compare their receipt to
            # the completion clock, not the earlier frozen poll-start time.
            now = self.clock()
            if (
                first_running is None
                and isinstance(o, ProviderObservation)
                and o.state == "running"
                # A group-level ``running`` is not a running instance when the read positively
                # says no machine is assigned (a count of zero). An unsaid count (an adapter
                # that cannot say) keeps the running-seconds cap fail closed; it never fires
                # the allocation deadline either way (``_allocation_waited`` needs a count).
                and o.instance_count != 0
            ):
                first_running = now
                with self.db:
                    self.db.execute(
                        "UPDATE assignments SET first_running=? "
                        "WHERE operation=? AND first_running IS NULL",
                        (now, operation),
                    )
            if now >= a.effective_deadline(first_running):
                reason, stopping = "deadline", True
            elif now - row[1] >= a.heartbeat_seconds:
                reason, stopping = "control_disconnect", True
            exact = isinstance(o, ProviderObservation) and (
                o.organization,
                o.project,
                o.group_id,
                o.group_name,
                o.image_digest,
            ) == (a.organization, a.provider_project, a.group_id, a.group_name, a.image_digest)
            fresh = (
                isinstance(o, ProviderObservation) and 0 <= now - o.observed_at <= a.poll_seconds
            )
            if isinstance(o, ProviderObservation) and not exact:
                stop_safe = False
            if exact and fresh and not stopping:
                # Counted before the allocation branches below, so a machine seen after a run
                # was caught running is still recorded; the stop is decided further down.
                start_failure = self._start_failure_machines(operation, o, first_running)
            if (
                exact
                and fresh
                and o.prior_allocation_id is not None
                and o.allocation_id != o.prior_allocation_id
            ):
                if self._may_rebind(operation, first_running, stopping):
                    self._rebind(operation, allocation, o.allocation_id, now)
                    terminal = o.state == "stopped" and not uncertain
                else:
                    reason, stopping, uncertain = "allocation_changed", True, True
                    change_detail = _change_detail(o, o.prior_allocation_id)
            elif not exact or not fresh or o.state not in {"running", "stopped", "pending"}:
                reason, stopping = "provider_unknown", True
            elif allocation == "unallocated" and o.allocation_id != "unallocated":
                allocation = o.allocation_id  # a later raise in this tick sees the placement
                with self.db:
                    self.db.execute(
                        "UPDATE assignments SET assigned_allocation=? WHERE operation=?",
                        (allocation, operation),
                    )
                terminal = o.state == "stopped" and not uncertain
            elif o.allocation_id != allocation:
                if self._may_rebind(operation, first_running, stopping):
                    self._rebind(operation, allocation, o.allocation_id, now)
                    terminal = o.state == "stopped" and not uncertain
                else:
                    reason, stopping, uncertain = "allocation_changed", True, True
                    change_detail = _change_detail(o, allocation)
            else:
                terminal = o.state == "stopped" and not uncertain
            if (
                exact
                and fresh
                and (
                    allocation != "unallocated"
                    or o.allocation_id != "unallocated"
                    or first_running is not None
                    or (o.instance_count or 0) > 0
                )
            ):
                self._latch_assigned_at(operation, now)
            if reason is None and not stopping and not terminal and exact and fresh:
                allocated = allocation != "unallocated" or o.allocation_id != "unallocated"
                waited = self._allocation_waited(
                    operation, o, allocated=allocated, first_running=first_running, now=now
                )
                if waited is not None:
                    reason, stopping = ALLOCATION_TIMEOUT_REASON, True
                    allocation_waited = waited
            if reason is None and not stopping and not terminal and exact and fresh:
                if start_failure is not None:
                    reason, stopping = START_FAILURE_REASON, True
            if (
                reason == "deadline"
                and exact
                and fresh
                and first_running is None
                and allocation == "unallocated"
                and o.allocation_id == "unallocated"
                and o.instance_count == 0
            ):
                # The route limit was reached with a started group that never had an instance:
                # a placement failure, recorded like the allocation deadline's (retryable).
                never_allocated = self._never_allocated(operation, now)
        except Exception as error:
            failed_at = self.clock()
            try:
                expired = (
                    None
                    if stopping or first_running is not None or allocation != "unallocated"
                    else self._allocation_expired(operation, failed_at)
                )
            except Exception:
                expired = None  # cannot tell: record the failure as before, never a timeout
            if expired is not None:
                # No instance was ever seen, the clock started and has run out: a stretch of
                # failed or unknown reads must not keep the deadline from firing. Stopping
                # a group nothing was seen to run on is the fail-closed direction.
                reason, stopping, allocation_waited = ALLOCATION_TIMEOUT_REASON, True, expired
                retry_prefix = None
            else:
                retry_prefix = self._may_retry_read(
                    operation, error, first_running, allocation, stopping, fail_since, failed_at
                )
            if expired is not None:
                pass
            elif retry_prefix is not None:
                # The window opens at this poll's start, the same instant its retry event is
                # stamped with, so every retry of the window counts from fail_since.
                fail_since = now if fail_since is None else fail_since
                retry_detail = read_failure_detail(error)
            else:
                reason, stopping = "provider_unavailable", True
        provisioning = None
        if reason is None and not stopping and not terminal:
            # Read-independent: a group nothing was ever placed on, seen running or served by
            # custody is cancelled at the provisioning bound even when no read ever said it
            # started (the allocation deadline's clock never ran) or every read failed.
            try:
                provisioning = self._provisioning_expired(operation, self.clock())
            except Exception:
                provisioning = None  # cannot tell: never a timeout
            if provisioning is not None:
                reason, stopping, allocation_waited = ALLOCATION_TIMEOUT_REASON, True, provisioning
        start_silent = None
        if reason is None and not stopping and not terminal:
            # ADR 0299: a machine was assigned but the workload never called in. Database state
            # and the adapter's positive ``custody_work_started is False`` only.
            try:
                start_silent = self._start_silent_expired(operation, self.clock())
            except Exception:
                start_silent = None  # cannot tell: never a stop of this kind
            if start_silent is not None:
                reason, stopping = START_SILENT_REASON, True
        if reason == "deadline" and never_allocated is None and first_running is None:
            # The route limit reached a group that never ran: without a fresh zero-instance read
            # (a failed read, counts not said, the clock never started) the same never-placed
            # evidence still makes it a placement failure, not the workload's.
            try:
                never = self._never_ran(operation)
            except Exception:
                never = None
            if never is not None:
                never_allocated = max(0.0, now - never[0])
        with self.db:
            self.db.execute(
                "UPDATE assignments SET last_poll=?,stopping=?,allocation_uncertain=?,"
                "read_fail_since=? WHERE operation=?",
                (now, int(stopping), int(uncertain), fail_since, operation),
            )
            if retry_detail is not None:
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                    (
                        operation,
                        now,
                        retry_prefix
                        + json.dumps(
                            {"reason": retry_detail[0], "field": retry_detail[1]},
                            separators=(",", ":"),
                        ),
                    ),
                )
            if stopping and not row[4] and reason:
                # Durable cause of this guardian's own stop decision: the reason column
                # is overwritten later (e.g. exact_terminal_and_sealed), this is not.
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                    (operation, now, STOP_CAUSE_PREFIX + reason),
                )
                if reason == "allocation_changed" and change_detail is not None:
                    # ADR 0226: what the read that decided it returned, and on what basis (the
                    # reason stays ``allocation_changed``; this is its detail).
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                        (
                            operation,
                            now,
                            ALLOCATION_CHANGE_DETAIL_PREFIX
                            + json.dumps(change_detail, sort_keys=True, separators=(",", ":")),
                        ),
                    )
                if reason == START_FAILURE_REASON and start_failure is not None:
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                        (
                            operation,
                            now,
                            START_FAILURE_PREFIX
                            + json.dumps({"machines": start_failure}, separators=(",", ":")),
                        ),
                    )
                if reason == START_SILENT_REASON and start_silent is not None:
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                        (
                            operation,
                            now,
                            START_SILENT_PREFIX
                            + json.dumps(start_silent, sort_keys=True, separators=(",", ":")),
                        ),
                    )
                if reason == "deadline" and never_allocated is not None:
                    allocation_waited = never_allocated
                if (
                    reason in {ALLOCATION_TIMEOUT_REASON, "deadline"}
                    and allocation_waited is not None
                ):
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                        (
                            operation,
                            now,
                            ALLOCATION_TIMEOUT_PREFIX
                            + json.dumps(
                                {
                                    "elapsed_seconds": int(allocation_waited),
                                    "deadline_seconds": (
                                        int(allocation_waited)
                                        if self.allocation_seconds is None or reason == "deadline"
                                        else self.provisioning_seconds
                                        if provisioning is not None
                                        else self.allocation_seconds
                                    ),
                                },
                                separators=(",", ":"),
                            ),
                        ),
                    )
            if reason:
                self.db.execute(
                    "UPDATE assignments SET reason=? WHERE operation=?", (reason, operation)
                )
        if terminal:
            manifest = self.custody.seal_operation(a.binding)
            with self.db:
                self.db.execute(
                    "INSERT INTO events(operation,at,kind) VALUES(?,?,'exact_terminal')",
                    (operation, now),
                )
                self.db.execute(
                    "UPDATE assignments SET status='stopped',reason='exact_terminal_and_sealed',"
                    "stopping=1,orphan=0,manifest=? WHERE operation=?",
                    (json.dumps(manifest, sort_keys=True), operation),
                )
            return self.status(operation)
        if stopping:
            # Close external writers immediately, including outage/identity loss.
            # Custody failure must not suppress independently authorized stop.
            try:
                self.custody.close_writers(a.binding)
            except Exception:
                with self.db:
                    self.db.execute(
                        "UPDATE assignments SET reason='custody_unknown' WHERE operation=?",
                        (operation,),
                    )
            if now >= row[3] and stop_safe:
                # Persist stop intent and next allowed retry before network. Only
                # this exact immutable assignment may be retried; never create/start.
                with self.db:
                    self.db.execute(
                        "UPDATE assignments SET next_stop=?,status='unknown',orphan=1 "
                        "WHERE operation=?",
                        (now + a.stop_retry_seconds, operation),
                    )
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,'stop_intent')",
                        (operation, now),
                    )
                try:
                    result = self.stop(a)
                    kind = "stop_pending" if result == "pending" else "stop_unknown"
                except Exception:
                    kind = "stop_unknown"
                with self.db:
                    self.db.execute(
                        "INSERT INTO events(operation,at,kind) VALUES(?,?,?)",
                        (operation, now, kind),
                    )
            with self.db:
                self.db.execute(
                    "UPDATE assignments SET status='unknown',orphan=1 WHERE operation=?",
                    (operation,),
                )
        return self.status(operation)

    def run(self, *, shutdown: Callable[[], bool], sleep=time.sleep):
        """Separate-service entry seam; shutdown never claims workloads stopped."""
        while not shutdown():
            for (operation,) in self.db.execute(
                "SELECT operation FROM assignments WHERE status!='stopped'"
            ).fetchall():
                self.tick(operation)
            sleep(1)
