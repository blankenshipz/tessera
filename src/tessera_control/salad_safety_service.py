"""Independent Salad stop/custody HTTPS service. Default CLI has zero effects.

Administrator RPC and workload JWT are distinct identities. Run on a separately
supervised trusted server, never in control/proxy/workload. Runtime configuration,
TLS keys and credential references are explicitly provisioned, not discovered.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import http.client
import json
import math
import os
import random
import re
import selectors
import signal
import socket
import sqlite3
import ssl
import stat
import struct
import sys
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tessera_worker.provider_inputs import _origin
from tessera_worker.service_loop import HEALTH_SCHEMA, write_health

from .address_family import configured_preference
from .exit_codes import CONFIG_CHECK_SCHEMA, CONFIG_REFUSED, OK, RUNTIME_FAILURE
from .models import ExecutionSpec
from .remote_execution_models import (
    SALAD_PROVISIONING_ALLOWANCE_SECONDS,
    RemoteExecutionPackage,
    RemoteProposal,
    derived_salad_argv,
    route_window_limit,
)
from .route_width import UNSHARED_BUDGET_WIDTH_MAX, request_budget_report
from .salad_call_stats import SaladCallStats, stale_resend
from .salad_custody import CustodyBinding, SaladCustody, private_database
from .salad_events import empty_record
from .salad_exit_watch import ContainerExitWatch, nonzero_exit_codes
from .salad_guardian import (
    ACCOUNTING_UNAVAILABLE_CAUSE,
    DEFAULT_ALLOCATION_SECONDS,
    DEFAULT_FIRST_CALL_SECONDS,
    DEFAULT_PRESTART_READ_DEADLINE_SECONDS,
    MAX_ALLOCATION_SECONDS,
    MAX_FIRST_CALL_SECONDS,
    MAX_PRESTART_READ_DEADLINE_SECONDS,
    MAX_PRESTART_REBINDS_LIMIT,
    MAX_PROVISIONING_SECONDS,
    MIN_ALLOCATION_SECONDS,
    MIN_FIRST_CALL_SECONDS,
    MIN_PROVISIONING_SECONDS,
    POSTSTART_READ_WINDOW_SECONDS,
    REASON_OPERATOR_LOST_CREATE_HELD,
    REASON_UNCONFIRMED_DEADLINE_HELD,
    RECONCILE_OPERATOR,
    RECONCILE_PROVIDER,
    SERVICE_STOP_CAUSES,
    STOP_ONLY_RECOVERY_CAUSE,
    WORKLOAD_FAILED_REASON,
    GuardianAssignment,
    ProviderObservation,
    SaladGuardian,
    is_deterministic_read_failure,
    is_transient_read_failure,
)
from .salad_http import CREATE_DEADLINE_SECONDS, REQUEST_TIMEOUT_SECONDS, SaladHTTPTransport
from .salad_input_delivery import GuardianInputs
from .salad_keepalive import ProviderSession
from .salad_limiter import (
    DEFAULT_REQUESTS_PER_MINUTE,
    SaladLimiter,
    validate_requests_per_minute,
)
from .salad_presend import PRESEND_DETAILS
from .salad_request_ledger import RequestLedger, ledger_path
from .salad_secret_files import PrivateFileSecretResolver
from .salad_workload_contract import (
    INPUT_RANGE_BYTES,
    INPUT_REPLY_BYTES,
    LEGACY_OUTPUT_NAME,
    OUTPUT_CHUNK_BYTES,
    RESERVED_UPLOAD_GRACE_SECONDS,
    WORKLOAD_FAILURE_REASONS,
    WORKLOAD_REASONS_HEADER,
    WORKLOAD_REASONS_HEADER_VALUE,
    output_call_budget,
)
from .salad_workload_jwt import SaladWorkloadJWT, normalized_uuid, strict_json
from .store import _parse_utc, canonical_digest


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@contextmanager
def alarm_budget(seconds):
    """Absolute main-thread budget, preserving any enclosing request deadline."""

    def expired(*unused):
        raise TimeoutError("service_deadline")

    previous_handler = signal.signal(signal.SIGALRM, expired)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    budget = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.setitimer(signal.ITIMER_REAL, budget)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            signal.setitimer(
                signal.ITIMER_REAL,
                max(0.000001, previous_timer[0] - (time.monotonic() - started)),
                previous_timer[1],
            )


def read_admin_frame(connection):
    """Read one newline-terminated admin frame within the frame deadline and size cap."""
    deadline = time.monotonic() + UNIX_ADMIN_FRAME_SECONDS
    raw = bytearray()
    while not raw.endswith(b"\n"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("frame_deadline")
        connection.settimeout(remaining)
        part = connection.recv(65536)
        if not part or len(raw) + len(part) > UNIX_ADMIN_FRAME_BYTES:
            raise ValueError("invalid_frame")
        raw.extend(part)
    return raw


def _private_file_info_ok(info, cap):
    return not (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size > cap
    )


def private_read(path, cap=16384):
    path = Path(path).absolute()
    for parent in path.parents:
        if parent.is_symlink():
            raise ValueError("unsafe_file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not _private_file_info_ok(os.fstat(fd), cap):
            raise ValueError("unsafe_file")
        return os.read(fd, cap + 1)
    finally:
        os.close(fd)


def private_file_check(path, cap=16384):
    """The checks of ``private_read`` (symlinks, type, owner, mode 0600, link count, size)
    without reading a byte of the file."""
    path = Path(path).absolute()
    for parent in path.parents:
        if parent.is_symlink():
            raise ValueError("unsafe_file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not _private_file_info_ok(os.fstat(fd), cap):
            raise ValueError("unsafe_file")
    finally:
        os.close(fd)


STARTED = frozenset({"running", "stopping"})


def _read_shape(observation):
    """What a read returned besides identities (ADR 0226 read record): the single instance's
    state and version, and how many instances it listed. Closed values only."""
    instances = observation.get("instances") if type(observation) is dict else None
    if type(instances) is not list:
        return {"instances": None}
    shape = {"instances": len(instances)}
    if len(instances) == 1 and type(instances[0]) is dict:
        state = instances[0].get("state")
        version = instances[0].get("version")
        shape["state"] = state if type(state) is str and len(state) <= 20 else None
        shape["version"] = version if type(version) is int else None
    return shape


def _flagged_identity(row):
    """``(allocation, machine)`` of a change that failed closed (ADR 0226), else None."""
    if not row.get("allocation_uncertain") or not row.get("allocation_pending"):
        return None
    try:
        pending = json.loads(row["allocation_pending"])
    except ValueError:
        return None
    if type(pending) is not dict or pending.get("flagged") not in CHANGE_BASES:
        return None
    allocation = pending.get("allocation") or pending.get("last_allocation")
    machine = pending.get("machine") or pending.get("last_machine")
    if type(allocation) is not str or type(machine) is not str:
        return None
    return allocation, machine


# ADR 0226: a changed instance or machine identity on a custody-started frame is acted on only
# once confirmed: a second successful fresh read, at least this many seconds after the first,
# that shows the same changed identity. Until then the bound identity stays (the workload's own
# Salad-signed token is still checked against the bound machine on every call).
ALLOCATION_CONFIRM_GAP_SECONDS = 15  # a later guardian poll, never a back-to-back read
# The longest an unconfirmed change may stay unknown (failed, empty or partial reads keep it
# unknown): the post-start read window. Past it the existing fail-closed path applies, with the
# read-degradation basis.
ALLOCATION_CONFIRM_SECONDS = POSTSTART_READ_WINDOW_SECONDS
ALLOCATION_READ_KIND = "allocation_read"
ALLOCATION_CHANGE_KIND = "allocation_change"
ALLOCATION_BASIS_CONFIRMED = "confirmed_two_reads"
ALLOCATION_BASIS_DEGRADED = "allocation_read_degraded"
ALLOCATION_BASIS_WRITE = "write_while_unconfirmed"
CHANGE_BASES = frozenset(
    {ALLOCATION_BASIS_CONFIRMED, ALLOCATION_BASIS_DEGRADED, ALLOCATION_BASIS_WRITE}
)
PRE_START = frozenset({"allocating", "downloading", "creating"})
# Most billed time a run can hide between two guardian polls. The loop runs only
# between requests on the single thread, and serve() handles at most one unix admin
# frame (UNIX_ADMIN_FRAME_SECONDS read + UNIX_ADMIN_BUDGET_SECONDS) and then one HTTPS
# request (at most CHUNK_REQUEST_SECONDS) between loop passes, so the gap must cover
# all three plus one worst-case loop pass (LOOP_PASS_ALLOWANCE_SECONDS, below). Further unix
# and HTTPS calls in a pass are charged to the slack (IPC_PASS_DRAIN_SECONDS and
# HTTPS_PASS_DRAIN_SECONDS, below), also asserted against this gap:
# 2 + 10 + 20 + 12 = 44 <= 60; asserted below from the constants. The gap is 60, not 45, because
# it is also the post-start tolerance for transient provider and rate reads (ADR 0204).
UNSEEN_RUN_GAP_SECONDS = 60
# The guardian's post-start read-retry window is part of the same unseen gap, so retrying a
# transient status read never lets billed time exceed what admission already counted.
assert POSTSTART_READ_WINDOW_SECONDS == UNSEEN_RUN_GAP_SECONDS
# A transient published-rate read failure on a running frame with a known last rate is
# tolerated (ADR 0204, amending ADR 0031's price-read rule) while the last good observation is
# at most this old: accrual and the per-run cap check continue at the last known rate, and the
# frame is fenced when the window ends, a read shows the price changed, or required exposure
# at the last rate exceeds the cap. Deterministic failures (stale or mismatched observation,
# credential refusal, any other error) still fence at once. Same bound as the guardian's
# post-start read window, so one brief provider outage is tolerated for one charged gap.
RATE_STALE_WINDOW_SECONDS = POSTSTART_READ_WINDOW_SECONDS
# ADR 0333: the frame branch (and the ``reserved`` status reason) of a frame whose group is
# recorded but whose guardian assignment is not armed yet.
BIND_PENDING = "bind_pending"
assert RATE_STALE_WINDOW_SECONDS <= UNSEEN_RUN_GAP_SECONDS
# One published-price read per GPU class, shared by every caller (memory only). A successful
# read is reused by any frame with the same organization, GPU class, priority and resources
# while its observation is at most PRICE_SHARE_SECONDS old; otherwise the caller reads as
# before. Only local work follows a shared hit before ``_budget``'s unchanged 5 s freshness
# check, so a shared price is never judged stale by it. Each loop pass refreshes a class
# whose shared price is older than PRICE_REFRESH_SECONDS, so heartbeats and admission calls
# normally hit. A failed refresh stores nothing: each frame then reads for itself, exactly as
# before. A CPU-only route makes no provider read and never uses the shared price.
PRICE_SHARE_SECONDS = 3.0
PRICE_REFRESH_SECONDS = 2.5
assert PRICE_REFRESH_SECONDS < PRICE_SHARE_SECONDS
assert PRICE_SHARE_SECONDS + 2 <= 5
# v0.150.0 limiter (salad_limiter.py): a loop poll may be skipped for rate only while the
# frame's last completed tick is younger than this (running / not yet seen running) and the
# measured pass pace leaves room before the missed-poll bound; otherwise it is sent as P1.
# A binding (P1) read outside a pass waits at most LIMITER_P1_WAIT_SECONDS for a slot.
POLL_MAX_DEFER_SECONDS = 20.0
POLL_MAX_DEFER_PRESTART_SECONDS = 15.0
LIMITER_P1_WAIT_SECONDS = 1.0
# The one post-stop events read (start-failure evidence) is binding (P1) and is never dropped
# before its claim: its own daemon thread waits at most this long for a P1 slot, then records
# the closed outcome ``unavailable`` (counted as a deferred P1) instead of sending.
EVENTS_READ_WAIT_SECONDS = 20.0
# The slowest pre-start cadence (15 s) plus its deferral stays inside half the unseen gap.
assert 15 + POLL_MAX_DEFER_PRESTART_SECONDS <= UNSEEN_RUN_GAP_SECONDS / 2
# Provider reads (published rate, group/instance): one fast transient failure (a Salad
# 5xx or reset, reported as provider_unknown) is retried, still fail-closed. At most
# len(BACKOFF) + 1 attempts per read; a retry starts only if another full read (the
# transport's request timeout) still fits PROVIDER_READ_BUDGET_SECONDS, measured from the
# first read of its kind (rate, or group/instance) in the loop pass and shared by every read
# of that kind in it; no retry runs past the window (first attempts are unchanged). A read
# that fails by timing out (a full transport deadline) is retried like any other transient
# failure, if the window still has room for its backoff and another full read.
PROVIDER_READ_BACKOFF_SECONDS = (0.2, 0.4)
PROVIDER_READ_ATTEMPTS = len(PROVIDER_READ_BACKOFF_SECONDS) + 1
PROVIDER_READ_SECONDS = float(REQUEST_TIMEOUT_SECONDS)
PROVIDER_READ_BUDGET_SECONDS = 4.5
# ADR 0298: the service-level record of this guardian's Salad reads (``provider_reads`` in the
# read-only capacity answer) keeps failures for this long; the executor defers a launch on it.
# ADR 0298: the reserve's refusal when its fresh rate read gave up on a transient failure.
RATE_UNREADABLE = "rate_unreadable"
# This service's own request budget refused a read before it was sent (``_limit_wait``).
RATE_DEFERRED = "rate_deferred"
PROVIDER_READ_HEALTH_WINDOW_SECONDS = 120
# A refused workload call, and a failed provider read, record their closed code at most
# this often per code (per reservation).
WORKLOAD_REFUSAL_DEDUP_SECONDS = 60
# Worst-case loop pass: the full retry window (retries never run past it), then the
# first attempts of the group read and a follow-up instance read (each bounded by the
# transport deadline), plus 1 s for the pass's local work. Retries only start inside
# the window, so this is the whole pass, not just its retry part.
# The rate read and the group/instance reads each have their own window per pass, so a
# slow rate read cannot starve a group-read retry (and vice versa). Group and instance
# reads share ONE kind (provider_read_failed); a third kind would put the worst case past
# the unseen-run gap, so the set is pinned here and asserted against the gap below.
# The allowance is per pass for the reservation being polled: each further reservation's
# first attempts are bounded only by the transport deadline, not by these windows.
PROVIDER_READ_WINDOW_KIND_NAMES = frozenset({"rate_read_failed", "provider_read_failed"})
PROVIDER_READ_WINDOW_KINDS = len(PROVIDER_READ_WINDOW_KIND_NAMES)
RATE_READ_KIND = "rate_read_failed"
PROVIDER_READ_KIND = "provider_read_failed"
# Companion event kind suffix: the closed transport diagnostics of the same read failure.
READ_FAILURE_REASON_SUFFIX = "_reason"
LOOP_PASS_ALLOWANCE_SECONDS = (
    PROVIDER_READ_WINDOW_KINDS * PROVIDER_READ_BUDGET_SECONDS + PROVIDER_READ_SECONDS + 1.0
)
# A read that failed by timing out (a full PROVIDER_READ_SECONDS) still gets one retry.
assert 2 * PROVIDER_READ_SECONDS + PROVIDER_READ_BACKOFF_SECONDS[0] <= PROVIDER_READ_BUDGET_SECONDS
# The per-request timeout is separate from, and far shorter than, the pre-start deadline.
assert PROVIDER_READ_SECONDS * 10 <= DEFAULT_PRESTART_READ_DEADLINE_SECONDS
# Exact provider read that may close an uncertain orphan, at most this often.
CLOSE_CHECK_SECONDS = 15
# Phase cadence of the loop's provider poll (v0.150.0 lane 6). A frame that ever ran stays on
# the running cadence; only a bound, armed frame whose read this tick positively showed nothing
# running yet is polled at the slower pre-start cadence. A stopping frame is confirmed fast
# for its first STOP_CONFIRM_FAST_SECONDS, then at the running cadence.
RUNNING_POLL_SECONDS = 5
PRESTART_POLL_SECONDS = 15
STOP_CONFIRM_POLL_SECONDS = 2
STOP_CONFIRM_FAST_SECONDS = 20
UNIX_ADMIN_FRAME_SECONDS = 2
UNIX_ADMIN_BUDGET_SECONDS = 10
# Admin requests are judged against the guardian loop at acceptance (see admin()).
# Acceptance is stamped before the unix frame read, so a request may legitimately
# finish up to frame read + admin alarm after it; the HTTPS admin alarm (REQUEST_SECONDS,
# asserted below) is shorter. A completion beyond this window is refused.
ADMIN_ACCEPT_WINDOW_SECONDS = UNIX_ADMIN_FRAME_SECONDS + UNIX_ADMIN_BUDGET_SECONDS
# The loop must have completed a pass within this many seconds before acceptance.
ADMIN_LOOP_FRESH_SECONDS = 2
# Refusal codes on the trusted unix admin socket: closed identifiers only.
REFUSAL_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Largest admin frame on the trusted unix socket. A workload_v1 reserve carries the
# proposal and the runtime package, each embedding the reviewed contract (up to 128
# pinned fetches, a 64 KiB inline manifest, 32 argv tokens of 256 chars), so real
# reserves exceed the old 16 KiB cap (a 53-fetch contract is ~40 KiB). 512 KiB bounds
# the worst case with headroom; the socket is local and peer-uid checked, and the
# read is still bounded by UNIX_ADMIN_FRAME_SECONDS.
UNIX_ADMIN_FRAME_BYTES = 512 * 1024
# Request bodies: every path keeps the original cap except one chunk upload, which
# is a JSON envelope around at most OUTPUT_CHUNK_BYTES of base64 content.
REQUEST_BODY_BYTES = 131072
OUTPUT_CHUNK_BODY_BYTES = OUTPUT_CHUNK_BYTES * 4 // 3 + 4096
# Request time budget (all wall clock, measured from accept on the single guardian
# thread; the guardian loop runs only between requests):
#   * HEADER_READ_SECONDS: TLS handshake, request line and headers, until the cheap
#     pre-auth check passes. An unauthenticated client never holds the thread longer.
#   * body: ``length / BODY_FLOOR_BYTES_PER_SECOND + BODY_GRACE_SECONDS``. The floor
#     is 1.5 Mbit/s (187,500 B/s); a maximal 1.34 MiB chunk envelope (1,402,197 B)
#     gets 8.48 s, a 128 KiB small body 1.70 s. A slower sender is cut off.
#   * POST_BODY_WORK_SECONDS: auth, provider read (2 s bound), custody write and
#     reply (2 s socket bound) after the body.
# The alarm is the hard cap on the whole request. Small paths keep 10 s
# (3 + 1.70 + 5 = 9.7); only an already pre-authenticated chunk upload may run to 20 s
# (3 + 8.48 + 5 = 16.5, 3.5 s spare).
BODY_FLOOR_BYTES_PER_SECOND = 187_500
BODY_GRACE_SECONDS = 1.0
HEADER_READ_SECONDS = 3.0
POST_BODY_WORK_SECONDS = 5.0
REQUEST_SECONDS = 10.0
CHUNK_REQUEST_SECONDS = 20.0


def body_read_seconds(length):
    return length / BODY_FLOOR_BYTES_PER_SECOND + BODY_GRACE_SECONDS


BODY_READ_SECONDS = body_read_seconds(REQUEST_BODY_BYTES)  # small-body paths
OUTPUT_CHUNK_BODY_SECONDS = body_read_seconds(OUTPUT_CHUNK_BODY_BYTES)
assert HEADER_READ_SECONDS + BODY_READ_SECONDS + POST_BODY_WORK_SECONDS < REQUEST_SECONDS
assert (
    HEADER_READ_SECONDS + OUTPUT_CHUNK_BODY_SECONDS + POST_BODY_WORK_SECONDS < CHUNK_REQUEST_SECONDS
)
assert (
    UNIX_ADMIN_FRAME_SECONDS
    + UNIX_ADMIN_BUDGET_SECONDS
    + CHUNK_REQUEST_SECONDS
    + LOOP_PASS_ALLOWANCE_SECONDS
    <= UNSEEN_RUN_GAP_SECONDS
)
assert REQUEST_SECONDS <= ADMIN_ACCEPT_WINDOW_SECONDS

# Operator range of ``max_open_billable_frames`` (ADR 0041 section 7.2, resolved question 4b):
# default 1, at most this many frames that may still bill at once. The range was 1..4; counts
# in that original range keep every bound and charge they had (ORIGINAL_MAX_OPEN_BILLABLE_FRAMES
# below). Counts above it scale the pass gap, the liveness clocks and their ceiling linearly, and
# charge the per-frame tick interval at admission instead of the pass gap (admission_gap_seconds).
MAX_OPEN_BILLABLE_FRAMES_LIMIT = 16
ORIGINAL_MAX_OPEN_BILLABLE_FRAMES = 4
assert 1 <= ORIGINAL_MAX_OPEN_BILLABLE_FRAMES <= MAX_OPEN_BILLABLE_FRAMES_LIMIT
# The unseen-run gap above is sized for a loop pass that reads ONE open frame. Each further open
# frame adds its own first-attempt provider requests to every pass (its retries share the pass's
# per-kind windows, already in LOOP_PASS_ALLOWANCE_SECONDS). v0.150.0 pass-shape rules: the
# uncertain-orphan close check never shares a turn with a stop (R1), and an unbound recovering
# probe that binds leaves the tick to the next pass (R2). Worst case per frame and turn: its own
# price read on a cache miss (1), the tick's observe (2) and the stop, an identity GET plus the
# POST (2) = 5 requests, each bounded by the transport deadline; the unbound probe turn makes 3.
# The seconds stay the pinned 16 (``unseen_run_gap_seconds`` is 60 + 16(n-1), which control and
# its tests rely on); the model only has to fit inside them (tests/test_guardian_pass_time_model).
EXTRA_FRAME_PASS_REQUESTS = 5
EXTRA_FRAME_PASS_SECONDS = 16.0
assert EXTRA_FRAME_PASS_REQUESTS * PROVIDER_READ_SECONDS <= EXTRA_FRAME_PASS_SECONDS


def unseen_run_gap_seconds(frames):
    """Most billed time a run can hide between two guardian polls when up to ``frames`` frames
    may bill at once: the one-frame gap plus each further frame's worst-case pass reads. With one
    frame it is exactly UNSEEN_RUN_GAP_SECONDS. Admission, accrual backdating and begin-once all
    charge this gap, so a longer pass never lets billed time exceed what admission counted."""
    return UNSEEN_RUN_GAP_SECONDS + (frames - 1) * EXTRA_FRAME_PASS_SECONDS


# ADR 0349: concurrent frame reads (``frame_read_concurrency``, 1..8, default 1: the serial pass
# above). A pass takes its frames in batches of that many. For each batch the loop thread first
# accounts and prices every frame and decides which are polled, then the polls' provider reads
# (EXTRA_FRAME_BATCH_REQUESTS each, one after the other) run side by side on short-lived threads,
# then the loop thread alone judges and stops frame by frame. So a frame's own serial share is
# its price read plus the stop, the close check or the probe's two reads
# (EXTRA_FRAME_SERIAL_REQUESTS), and each batch adds one frame's reads, whatever its size.
# The pinned seconds split EXTRA_FRAME_PASS_SECONDS, so one frame per batch is the serial gap.
FRAME_READ_CONCURRENCY_LIMIT = 8
EXTRA_FRAME_SERIAL_REQUESTS = 3
EXTRA_FRAME_BATCH_REQUESTS = 2
EXTRA_FRAME_SERIAL_SECONDS = 8.0
EXTRA_FRAME_BATCH_SECONDS = 8.0
# The loop thread waits this long for a batch: the bound one read's own ``alarm_budget`` has.
FRAME_READ_WAIT_SECONDS = 6.0
assert EXTRA_FRAME_SERIAL_REQUESTS + EXTRA_FRAME_BATCH_REQUESTS == EXTRA_FRAME_PASS_REQUESTS
assert EXTRA_FRAME_SERIAL_SECONDS + EXTRA_FRAME_BATCH_SECONDS == EXTRA_FRAME_PASS_SECONDS
assert EXTRA_FRAME_SERIAL_REQUESTS * PROVIDER_READ_SECONDS <= EXTRA_FRAME_SERIAL_SECONDS
assert EXTRA_FRAME_BATCH_REQUESTS * PROVIDER_READ_SECONDS <= FRAME_READ_WAIT_SECONDS
assert FRAME_READ_WAIT_SECONDS <= EXTRA_FRAME_BATCH_SECONDS


def effective_read_concurrency(frames, read_concurrency):
    """Frames read side by side: the setting above ORIGINAL_MAX_OPEN_BILLABLE_FRAMES frames,
    else 1. Up to four frames the pass, its gap and its charge stay exactly the serial ones."""
    return 1 if frames <= ORIGINAL_MAX_OPEN_BILLABLE_FRAMES else min(read_concurrency, frames)


def concurrent_run_gap_seconds(frames, read_concurrency=1):
    """``unseen_run_gap_seconds`` for a guardian that reads ``read_concurrency`` frames at once:
    each further frame adds its serial share and each further batch one frame's reads. With a
    concurrency of 1 it is exactly the serial gap."""
    batches = math.ceil(frames / effective_read_concurrency(frames, read_concurrency))
    return (
        UNSEEN_RUN_GAP_SECONDS
        + (frames - 1) * EXTRA_FRAME_SERIAL_SECONDS
        + (batches - 1) * EXTRA_FRAME_BATCH_SECONDS
    )


assert unseen_run_gap_seconds(1) == UNSEEN_RUN_GAP_SECONDS
for _frames in range(1, MAX_OPEN_BILLABLE_FRAMES_LIMIT + 1):
    assert (
        UNIX_ADMIN_FRAME_SECONDS
        + UNIX_ADMIN_BUDGET_SECONDS
        + CHUNK_REQUEST_SECONDS
        + LOOP_PASS_ALLOWANCE_SECONDS
        + (_frames - 1) * EXTRA_FRAME_PASS_SECONDS
        <= unseen_run_gap_seconds(_frames)
    )
    # The guardian's post-start read retry never outlasts the gap admission charges.
    assert POSTSTART_READ_WINDOW_SECONDS <= unseen_run_gap_seconds(_frames)
    # Concurrent reads never admit a longer gap than the serial pass, and one at a time is it.
    assert concurrent_run_gap_seconds(_frames) == unseen_run_gap_seconds(_frames)
    for _reads in range(1, FRAME_READ_CONCURRENCY_LIMIT + 1):
        assert (
            UNSEEN_RUN_GAP_SECONDS
            <= concurrent_run_gap_seconds(_frames, _reads)
            <= unseen_run_gap_seconds(_frames)
        )
del _frames, _reads


def log_unclosed_refusal(error, channel):
    """Journal line for a refusal without a closed code: the exception class only.

    ``internal`` and ``service_deadline`` say nothing about the cause; the class name
    (never the message, which may hold paths or values) makes the next one diagnosable.
    """
    if refusal_code(error) in {"internal", "service_deadline"}:
        print(f"guardian {channel} refusal: {type(error).__name__}", file=sys.stderr, flush=True)


class ProviderUnknown(ValueError):
    """A provider reply that was not observed. Its text stays the closed ``provider_unknown``
    (callers branch on that); ``reason`` / ``detail`` / ``field`` / ``request_kind`` carry the
    transport's closed diagnostics (never a value, body or organization/project path). The
    guardian reads them defensively, so an unlabeled failure is a generic transient one."""

    def __init__(
        self,
        reason=None,
        detail=None,
        field=None,
        request_kind=None,
        address_family=None,
        http_status=None,
        retry_after_seconds=None,
    ):
        super().__init__("provider_unknown")
        self.request_kind = request_kind
        # v0.150.0: the provider's HTTP status (e.g. 429) and Retry-After whole seconds, when
        # the transport reported them; None otherwise. Never a body or header text.
        self.http_status = http_status if type(http_status) is int else None
        self.retry_after_seconds = retry_after_seconds if type(retry_after_seconds) is int else None
        # Which address family the failed request connected over (ADR 0229); None: it never
        # connected (every family failed) or no transport family was reported.
        self.address_family = address_family if address_family in ("ipv4", "ipv6") else None
        self.reason = reason
        self.detail = detail
        self.field = field


def read_failure_diagnostics(error):
    """Closed (reason, detail, field, request_kind) of a failed provider read (tokens or None)."""
    if isinstance(error, TimeoutError):
        return "timeout", "timeout", None, None
    if isinstance(error, ProviderUnknown):
        return error.reason, error.detail, error.field, error.request_kind
    return None, None, None, None


def reserve_rate_refusal(error):
    """ADR 0298: the reserve's refusal for a failed fresh rate read.

    A read that gave up on a transient failure (timeouts, ``provider_unknown``; the bounded
    read retry marks it ``transient_read``) answers RATE_UNREADABLE so control can wait the
    outage out. A deterministic cause (credential refusal, stale or mismatched observation) or
    any unmarked error is returned unchanged (``rate_unknown`` and others), classified at once.
    """
    if (
        isinstance(error, ValueError)
        and error.args == ("rate_unknown",)
        and getattr(error, "transient_read", False) is True
    ):
        return ValueError(RATE_UNREADABLE)
    return error


def custody_refusal_status(error, status):
    """ADR 0315: the HTTPS status of a refused workload call. A call refused only because the
    guardian's own fresh provider read failed or timed out, after its token was verified for the
    bound machine (``custody_transient``, set by ``_bound_workload``), is 503: the runtime retries
    it as transient. Begin-once joins this (ADR 0336) for its own transient fresh provider read
    failure, after ``_begin_once_transient`` verified the token for the bound machine (a
    transient rate-read failure is tolerated by ``_budget`` within the stale-rate window and is
    fenced and refused 401 past it). So is an input call refused because the guardian's own
    control fetch failed (``salad_input_delivery``, ADR 0317), and an input or begin-once call
    refused only because the platform's own controller heartbeat was stale, after its token
    verified, its binding matched and its deadline was checked (ADR 0315 amendment, ADR 0336,
    ``_bound_workload``). Every other refusal keeps ``status`` (401 for identity and scope, for
    a stale guardian loop, and for a stale heartbeat on any other path)."""
    if status == 401 and getattr(error, "custody_transient", False) is True:
        return 503
    return status


def refusal_code(error):
    """Closed refusal code for the trusted unix admin socket.

    Only a ValueError carrying a single identifier-shaped message (our own
    ``raise ValueError("guardian_loop_unready")`` style) is echoed; anything else,
    including library errors whose text may hold paths or values, is "internal". A
    request alarm or provider deadline (``TimeoutError``) is the closed code
    "service_deadline", never its message.
    """
    if isinstance(error, TimeoutError):
        return "service_deadline"
    if (
        isinstance(error, ValueError)
        and len(error.args) == 1
        and type(error.args[0]) is str
        and REFUSAL_CODE.fullmatch(error.args[0])
    ):
        return error.args[0]
    return "internal"


# Staged input replies (/v1/workload/input) run under the chunk alarm. The workload
# reads each stored 4 MiB chunk in ranges of at most INPUT_RANGE_BYTES, so one reply is
# at most INPUT_REPLY_BYTES (1,402,197 B), sent at the same 1.5 Mbit/s floor: 8.48 s.
# Before it: headers, the small request body, auth plus one bounded provider read, and
# on a cache miss one control fetch of the stored chunk (a wall-clock alarm of
# INPUT_CONTROL_FETCH_SECONDS around the whole fetch, on top of the per-socket-operation
# timeout, so a slow-drip control cannot stretch it; the guardian keeps the verified
# chunk for the next ranges). 3 + 1.70 + 3 + 2.5 + 8.48 = 18.68 s < 20 s.
INPUT_PATH = "/v1/workload/input"
INPUT_AUTH_WORK_SECONDS = 3.0
INPUT_CONTROL_FETCH_SECONDS = 2.5
INPUT_REPLY_SECONDS = body_read_seconds(INPUT_REPLY_BYTES)
assert INPUT_REPLY_BYTES == INPUT_RANGE_BYTES * 4 // 3 + 4096
assert (
    HEADER_READ_SECONDS
    + BODY_READ_SECONDS
    + INPUT_AUTH_WORK_SECONDS
    + INPUT_CONTROL_FETCH_SECONDS
    + INPUT_REPLY_SECONDS
    < CHUNK_REQUEST_SECONDS
)
OUTPUT_CHUNK_PATH = "/v1/workload/output-chunk"
# Dispatch chain after a guardian "ready" admission, on the trusted server: the IPC
# reply (salad_server.IPC_TIMEOUT_SECONDS, asserted there to be <= the first term), a
# local authority/credential recheck (an allowance, not an enforced timeout) and one
# create POST with its own total client deadline (salad_http.CREATE_DEADLINE_SECONDS).
DISPATCH_IPC_SECONDS = 12
DISPATCH_RECHECK_SECONDS = 6
DISPATCH_CHAIN_SECONDS = DISPATCH_IPC_SECONDS + DISPATCH_RECHECK_SECONDS + CREATE_DEADLINE_SECONDS
# Lost-create resolution margin past the reservation's route deadline. A create can
# only be dispatched by the trusted server after a guardian "ready" admission, which
# is refused once recovery is set and at the stop deadline (<= route deadline), so a
# legitimate create is sent by about deadline + DISPATCH_CHAIN_SECONDS (30 s). The
# margin is 30 times that, to also cover Salad finishing (or asynchronously
# materialising, 202) a request it accepted after our client gave up: live, Salad
# created a group whose create our client had already abandoned. Only after this margin, a
# definite 404 on the exact reserved name and a project group list (HTTP 200) without
# it may a never-bound reservation become terminal. The 404 body is identical for a
# missing project, so only the list proves the project. See salad-spend-safety.md.
LOST_CREATE_MARGIN_SECONDS = 900
# A create the provider cleanly rejected (HTTP 400/422 ProblemDetails, reported by the
# trusted server) may be released before that margin. In the honest flow the safety
# comes from one create effect per route and its one-use claim nonce: the rejected POST
# was the route's only create. The report is accepted only after the reservation's
# last "ready" and sets recovery at once (no later ready, so no later create). As
# defence in depth the guardian also waits this long after max(report, last ready),
# covering a create admitted by that ready that is still in flight. The rejection is
# the caller's claim and never evidence: release still needs the exact-name 404 and a
# complete project list without the name, read by the guardian itself.
CREATE_REJECTED_SETTLE_SECONDS = 30
assert CREATE_REJECTED_SETTLE_SECONDS >= DISPATCH_CHAIN_SECONDS
# A reservation that never admitted a create (no "ready", ADR 0205) cannot have sent one: the
# trusted server asks for "ready" before every create, and "ready" is refused once recovery is
# set. Once in recovery, it may be released this long after its last heartbeat (covering a
# request still in flight), on the same exact-name 404 and complete project-list reads as the
# automatic lost-create path, instead of waiting out the route window plus the margin.
NEVER_READY_SETTLE_SECONDS = 30
assert NEVER_READY_SETTLE_SECONDS >= DISPATCH_CHAIN_SECONDS
assert LOST_CREATE_MARGIN_SECONDS >= 10 * DISPATCH_CHAIN_SECONDS
# Seconds between lost-create absence reads, and between late-group watch reads.
LOST_CREATE_READ_SECONDS = 15
LOST_CREATE_WATCH_INTERVAL_SECONDS = 60
# After resolution the guardian keeps reading the reserved name at a low rate for this
# long; a late group is bound and stopped by the existing stop path, and blocks again.
LOST_CREATE_WATCH_SECONDS = 86400
# Lost-create absence reads (the late-group watch and re-resolution) are provider reads made on
# the loop thread, which also serves reserve, bind and ticket IPC between passes. At most this
# many run in one pass, so a backlog (every frame resolved in the last day, right after a
# restart) is spread over passes and IPC is answered between them. A read that waits is only
# later; nothing is released, voided or unblocked by the wait.
LOST_CREATE_READS_PER_PASS = 1
# ADR 0228: the project group list is read at most once per pass (per project) and shared by
# every frame of that pass. A complete list decides a watched frame without its own read; only
# a partial or failed list leaves the frame its exact-name read, which takes the slot above. So
# a pass still makes at most one list read plus one exact read for absence, the same two
# requests the per-frame ``read_absence`` made (the pass bound in EXTRA_FRAME_PASS_REQUESTS).
# Lost-create absence and watch reads run only while the pass is younger than this, so a slow
# provider cannot stretch a pass and keep reserve, bind and ticket IPC waiting. A deferred read
# is only later; nothing is released or voided by the wait.
ABSENCE_PASS_BUDGET_SECONDS = 6.0
# A watch read that failed or timed out keeps the resolution (it learned nothing about the
# provider) and is retried every LOST_CREATE_READ_SECONDS. After this long without a successful
# read the frame enters the named ``needs_operator`` watch state with an event, and counts as
# an open frame again (fail closed), until a later read succeeds or an operator reconciles it.
# 30 min is 120 retries: longer than a provider blip, much shorter than the 24 h watch.
WATCH_READ_FAILURE_CLOCK_SECONDS = 1800
assert WATCH_READ_FAILURE_CLOCK_SECONDS < LOST_CREATE_WATCH_SECONDS
WATCH_STATES = ("ok", "retrying", "needs_operator")
# ADR 0238: a never-bound recovering frame whose lost-create absence cannot be proven (the
# project list is partial at 100+ groups, unavailable, or the exact read fails) runs this clock
# from the first unconfirmed attempt. When it has run, the frame enters the named
# ``needs_operator`` lost-create state (event and frame record, once). It stays reserved,
# recovering and counted as an open billable frame (nothing is released); its exact-name reads
# back off (below); the exit is a proven automatic absence or the operator attestation.
LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS = 1800
# Exact-name reads of a never-bound recovering frame run at most every LOST_CREATE_READ_SECONDS.
# In the needs-operator state they back off, doubling from the watch interval up to this bound,
# so a list that stays full cannot keep every pass reading every such frame. A name seen in the
# pass's shared list (even a partial one) is read at once.
LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS = 300
assert LOST_CREATE_WATCH_INTERVAL_SECONDS <= LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS
assert LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS < LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
LOST_CREATE_STATES = ("waiting", "unconfirmed", "needs_operator")
# ADR 0288: a never-bound recovering frame that stays in the needs-operator lost-create state
# (its absence unprovable because reads fail or the list is partial, never because a group was
# seen) is closed by the guardian itself once route deadline + this margin has passed on its own
# clock: ``reconciled`` as ``unconfirmed_deadline_held``, billed at the frame's per-run cap (its
# hold, the most the route window could spend), never at 0 cents. Control's say-so never closes
# it. The margin covers the lost-create margin and one whole unconfirmed clock after it.
UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS = 3600
assert (
    UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS
    >= LOST_CREATE_MARGIN_SECONDS + LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
)
# Closed reasons of an unproven absence that may end in that held close: the provider could not
# be read or listed completely. ``group_seen`` and ``group_listed`` (a group under the name) never.
UNCONFIRMED_HELD_REASONS = frozenset(
    {"read_failed", "list_partial", "list_unavailable", "malformed"}
)
# ADR 0238: IPC (heartbeat, ready, status, ...) on the unix admin socket is drained between
# frames of a pass and after it, not one call per pass. The first call of a pass is always
# served (the old one-call slot); a further call starts only while the pass's IPC time, both
# channels', is under this budget, or while its unix time alone is under the guarantee
# UNIX_PASS_DRAIN_SECONDS that HTTPS cannot spend (``ipc_may_start``). Either way the pass's
# unix calls stop at IPC_PASS_CALL_LIMIT, so a flood of calls can never starve frame work. The
# pass's whole IPC time stays within the bound proved at HTTPS_PASS_DRAIN_SECONDS, so the
# admitted unseen-run gap (and the cost it charges) is unchanged.
IPC_PASS_DRAIN_SECONDS = UNSEEN_RUN_GAP_SECONDS - (
    UNIX_ADMIN_FRAME_SECONDS
    + UNIX_ADMIN_BUDGET_SECONDS
    + CHUNK_REQUEST_SECONDS
    + LOOP_PASS_ALLOWANCE_SECONDS
)
assert IPC_PASS_DRAIN_SECONDS > 0
assert (
    IPC_PASS_DRAIN_SECONDS
    + ADMIN_ACCEPT_WINDOW_SECONDS
    + CHUNK_REQUEST_SECONDS
    + LOOP_PASS_ALLOWANCE_SECONDS
    <= UNSEEN_RUN_GAP_SECONDS
)
# A bound workload call (token bind, input, output) is refused once the last control heartbeat
# is this old. It is a refusal, not a stop, and stays stricter than the liveness stop clocks
# below (ADR 0238): heartbeats are answered between frames and between the HTTPS requests of a
# drain, on a unix budget HTTPS time cannot spend (UNIX_PASS_DRAIN_SECONDS), so a live
# controller's last heartbeat is not this old while workload requests are served. An input call
# refused only on a stale heartbeat is still answered 503 (transient), so a rare stretch past
# this bound costs the runtime a retry, not the pull (``_bound_workload``).
WORKLOAD_HEARTBEAT_FRESH_SECONDS = 30
# v0.150.0 lane 7: the oldest provider observation (seconds, both clocks) that may answer an
# input piece, the output plan or a non-final output chunk without a fresh provider read
# (``custody_observation_max_age_seconds``, 0..30, default 0: every custody call reads fresh).
MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS = 30
assert MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS <= WORKLOAD_HEARTBEAT_FRESH_SECONDS
# ADR 0293: the shortest custody-call client timeout a shipped GPU runtime uses (10 s; newer
# images allow 30 s per call). The guardian records a frame's own begin-once or retain call late
# (``workload_late``) when it served that call in an HTTPS drain that began after the loop had
# left its listener unattended, on its own frame and provider work, for longer than this in one
# contiguous stretch (or when it refused the call because the platform's own heartbeat was
# stale). Time spent serving HTTPS (any request, any frame's) and passes whose HTTPS budget was
# spent never count, so a workload flooding the listener cannot make its own call look late.
# Only the first request such a drain serves can be recorded (it waited through the stretch, or
# arrived within the after-pass drain's first wait of up to ``server.timeout``, about 0.2 s), a
# begin-once only while the frame is not yet begun, and a retain only on the frame's first retain
# attempt. A finding only: it never refuses or stops anything.
WORKLOAD_CLIENT_TIMEOUT_SECONDS = 10.0
# ADR 0293: the once-only custody calls whose lateness is recorded (begin-once, legacy retain).
LATE_RECORDED_PATHS = frozenset({"/v1/workload/begin-once", "/v1/workload/output"})
# ADR 0293: a begin-once idempotency key (the runtime's per-process random token): a replay of
# the same key on an already begun frame is answered granted again, never applied twice.
BEGIN_ONCE_KEY_PATTERN = re.compile(r"[0-9a-f]{32}")
# At most this many IPC calls in one pass, whatever their speed: unix calls and HTTPS requests
# each count against their own limit, so neither channel's flood can close the other's door.
IPC_PASS_CALL_LIMIT = 64
# HTTPS requests (workload custody calls and the HTTPS admin channel) are drained between frames
# of a pass and after it too, on the loop thread, not one request per pass. Each pass's IPC time
# (unix time U plus HTTPS time H, the slot's T included) stays within HTTPS_PASS_DRAIN_SECONDS +
# CHUNK_REQUEST_SECONDS (= IPC_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS +
# CHUNK_REQUEST_SECONDS, 16 + 12 + 20 = 48 s), the IPC part of the gap asserted above, so the
# admitted unseen-run gap (and what it charges) is unchanged. HTTPS time can never close the unix
# door (heartbeats, ready): unix has a guaranteed share, UNIX_PASS_DRAIN_SECONDS, judged on unix
# time only, which HTTPS keeps reserved while it is open.
#   * The first unix call of a pass is always served (ADR 0238). A further one starts while U is
#     under UNIX_PASS_DRAIN_SECONDS (guaranteed: HTTPS cannot spend it) or the pass's charged
#     IPC time U + H is under IPC_PASS_DRAIN_SECONDS (shared, the old rule). Each ends within
#     ADMIN_ACCEPT_WINDOW_SECONDS.
#   * The first HTTPS request of a pass is always served: the old one-request slot (T, at most
#     CHUNK_REQUEST_SECONDS: the request alarm runs from accept, TLS handshake included).
#   * A further HTTPS request starts, while the unix guarantee is open (U under
#     UNIX_PASS_DRAIN_SECONDS), only while H + T is under HTTPS_OWN_DRAIN_SECONDS (=
#     HTTPS_PASS_DRAIN_SECONDS - UNIX_PASS_DRAIN_SECONDS - ADMIN_ACCEPT_WINDOW_SECONDS: the
#     guarantee plus one unix call stay reserved); once it is spent, while U + H + T is under
#     HTTPS_PASS_DRAIN_SECONDS. It ends within CHUNK_REQUEST_SECONDS.
#   * Bound, by the last call to start. A guaranteed unix call: U ends under
#     UNIX_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS and every HTTPS request started with
#     the guarantee open, so H + T ends under HTTPS_OWN_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS.
#     A shared unix call: U + H ends under HTTPS_PASS_DRAIN_SECONDS, T within the chunk bound.
#     An HTTPS request: it started with U + H + T under HTTPS_PASS_DRAIN_SECONDS (with the
#     guarantee open, U is under UNIX_PASS_DRAIN_SECONDS and H + T under
#     HTTPS_OWN_DRAIN_SECONDS). Each case ends within HTTPS_PASS_DRAIN_SECONDS +
#     CHUNK_REQUEST_SECONDS.
# Unix calls are drained first at every drain point and again after every HTTPS request a drain
# serves, so a stream of input requests never holds a heartbeat back for more than one request.
HTTPS_PASS_DRAIN_SECONDS = IPC_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS
# The unix guarantee: a heartbeat is one row write and at most one rate read (2 s), so 4 s of
# unix time a pass, plus the call started under it, is several controllers' beats even on a slow
# provider; HTTPS keeps HTTPS_PASS_DRAIN_SECONDS - 4 - 12 = 12 s a pass, its slot included.
UNIX_PASS_DRAIN_SECONDS = 4
HTTPS_OWN_DRAIN_SECONDS = (
    HTTPS_PASS_DRAIN_SECONDS - UNIX_PASS_DRAIN_SECONDS - ADMIN_ACCEPT_WINDOW_SECONDS
)
assert ADMIN_ACCEPT_WINDOW_SECONDS < HTTPS_PASS_DRAIN_SECONDS
assert 0 < UNIX_PASS_DRAIN_SECONDS <= IPC_PASS_DRAIN_SECONDS
assert HTTPS_OWN_DRAIN_SECONDS > 0
assert (
    HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS + LOOP_PASS_ALLOWANCE_SECONDS
    <= UNSEEN_RUN_GAP_SECONDS
)
# ADR 0238: the liveness clocks (the service's heartbeat silence and the guardian's control
# disconnect, and the guardian's missed-poll bound) must cover the pass gap the service admits
# for its frame count (unseen_run_gap_seconds), or a slow healthy pass stops a healthy run. The
# heartbeat clocks default to that gap; the per-frame missed-poll clock to the worst per-frame
# tick interval (frame_tick_interval_seconds, about twice the gap, since each pass starts one
# frame later). A configured bound below its default refuses startup, and none may exceed this
# ceiling. The route deadline and the running cap are checked before these clocks and are
# unchanged, and admission already charges each run its whole per-run cap.
# LIVENESS_BOUND_MAX_SECONDS is that ceiling for every count in the original range 1..4 (216 s,
# twice the four-frame gap), so a bound refused there before is still refused. A larger count
# has its own ceiling, twice its own gap (liveness_bound_max_seconds); the widest is
# LIVENESS_BOUND_CEILING_SECONDS.
LIVENESS_BOUND_MAX_SECONDS = 2 * unseen_run_gap_seconds(ORIGINAL_MAX_OPEN_BILLABLE_FRAMES)


def liveness_bound_max_seconds(frames):
    """The most a configured liveness bound (heartbeat silence or missed poll) may be for
    ``frames``: LIVENESS_BOUND_MAX_SECONDS for the original range 1..4, else twice the pass gap
    for that count (its own default missed-poll bound, so a default is never refused)."""
    return max(LIVENESS_BOUND_MAX_SECONDS, 2 * unseen_run_gap_seconds(frames))


LIVENESS_BOUND_CEILING_SECONDS = liveness_bound_max_seconds(MAX_OPEN_BILLABLE_FRAMES_LIMIT)


def frame_tick_interval_seconds(frames, read_concurrency=1):
    """ADR 0238: the worst interval between two guardian ticks of one frame when up to
    ``frames`` frames may bill at once. Each pass starts one frame later (``_loop_pass``), so
    once per cycle a frame moves from first in one pass to last in the next: one start-to-start
    gap plus most of the next pass, at most twice the admitted pass gap. Clamped to
    liveness_bound_max_seconds (which it never exceeds for an admitted frame count). The
    guardian's missed-poll clock defaults to this, never to the start-to-start gap alone."""
    return min(
        2 * concurrent_run_gap_seconds(frames, read_concurrency),
        liveness_bound_max_seconds(frames),
    )


def admission_gap_seconds(frames, read_concurrency=1):
    """Unseen billed time charged on top of the running window: at admission, when accrual is
    backdated without an earlier unseen poll, and at begin-once. For the original range 1..4 it
    is the pass gap, exactly as before. Above it, a frame's own deadline and running cap are
    only checked when the pass reaches that frame, and with the rotation two ticks of one frame
    may be up to frame_tick_interval_seconds apart, so that whole interval is charged: a stop
    found late never bills past what admission counted. More frames only ever charge more.

    ``read_concurrency`` is the guardian's own (ADR 0349). Control and the live check know only
    the frame count and charge the serial gap, never less than the guardian does."""
    if frames <= ORIGINAL_MAX_OPEN_BILLABLE_FRAMES:
        return unseen_run_gap_seconds(frames)
    return frame_tick_interval_seconds(frames, read_concurrency)


def running_window_seconds(argv_binding, max_seconds, remaining):
    """Billed running window: workload runtime (+ upload grace for workload_v1), never longer
    than the ``remaining`` route window."""
    if argv_binding == "workload_v1":
        return min(max_seconds + RESERVED_UPLOAD_GRACE_SECONDS, remaining)
    return min(max_seconds, remaining)


def admission_billed_bound_seconds(argv_binding, max_seconds, remaining, frames):
    """Billed seconds the reserve admission charges against a route's ``max_cost_cents``: the
    running window plus the admission gap for ``frames`` open frames. Allocation and image pull
    are not billed, so the rest of the route window (the provisioning allowance) is not charged;
    it still bounds the deadline. ``reserve`` and the live check's pre-create cost check
    (``salad_live_check.SaladLiveSession.dispatch``) both call this, so the two bounds cannot
    drift apart (ADR 0291)."""
    return running_window_seconds(argv_binding, max_seconds, remaining) + admission_gap_seconds(
        frames
    )


def billed_bound_cents(rate, seconds):
    """``seconds`` of billed time at ``rate`` USD per hour, in exact (Decimal) cents."""
    return Decimal(rate) * Decimal(str(seconds)) * 100 / 3600


for _frames in range(1, MAX_OPEN_BILLABLE_FRAMES_LIMIT + 1):
    # Every admitted count's default bounds fit its own ceiling, and no ceiling passes the widest.
    assert unseen_run_gap_seconds(_frames) <= frame_tick_interval_seconds(_frames)
    assert frame_tick_interval_seconds(_frames) == 2 * unseen_run_gap_seconds(_frames)
    assert frame_tick_interval_seconds(_frames) <= liveness_bound_max_seconds(_frames)
    assert liveness_bound_max_seconds(_frames) <= LIVENESS_BOUND_CEILING_SECONDS
    assert unseen_run_gap_seconds(_frames) <= admission_gap_seconds(_frames)
    if _frames <= ORIGINAL_MAX_OPEN_BILLABLE_FRAMES:
        # The original range keeps its ceiling and its charge.
        assert liveness_bound_max_seconds(_frames) == LIVENESS_BOUND_MAX_SECONDS
        assert admission_gap_seconds(_frames) == unseen_run_gap_seconds(_frames)
    else:
        assert admission_gap_seconds(_frames) >= frame_tick_interval_seconds(_frames)
    if _frames > 1:
        # The charge never shrinks as the count grows.
        assert admission_gap_seconds(_frames) >= admission_gap_seconds(_frames - 1)
        for _reads in range(1, FRAME_READ_CONCURRENCY_LIMIT + 1):
            assert (
                admission_gap_seconds(_frames - 1, _reads)
                <= admission_gap_seconds(_frames, _reads)
                <= admission_gap_seconds(_frames)
            )
del _frames, _reads


# ADR 0228: a settled frame's group is deleted no sooner than this after the guardian first
# recorded the frame terminal. The post-stop events and container-log reads (each bounded by the
# transport deadline) are long done by then. Control applies the same constant to the frame's
# settlement, as a pre-filter only; the guardian's own check decides.
SETTLED_GROUP_MIN_AGE_SECONDS = 3600
# Per-operation authenticated request budget for the chunked-output endpoints:
# twice the planned chunks plus this slack (plan calls, retries, final-chunk acks).
OUTPUT_REQUEST_SLACK = 32
# Per-operation authenticated request budget for /v1/workload/input: twice the planned
# reads (one manifest plus every canonical 1 MiB range of the verified snapshot) plus
# this slack. Before the manifest is verified only the manifest read is planned.
INPUT_REQUEST_SLACK = 32
OUTPUT_PLAN_PATH = "/v1/workload/outputs"
FAILED_PATH = "/v1/workload/failed"
# Bound-workload calls whose token the guardian verifies (and charges) before its fresh provider
# read, so a refusal on a failed read is counted (``workload_read_failures``) and answered 503.
PROVIDER_READ_COUNTED_PATHS = frozenset({INPUT_PATH, OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH})
# ADR 0336: begin-once verifies its token only after its fresh provider read (the read may bind
# the machine), so it is not in the set above; a transient read failure on it is answered 503
# only after ``_begin_once_transient`` verified the token for the already-bound machine.
BEGIN_ONCE_PATH = "/v1/workload/begin-once"
# ADR 0328: the output calls whose trouble on the guardian's side is recorded per frame
# (``output_late``, ``output_cut_off``), and the closed refusal codes that mean the workload's
# own output content was refused (a spec or workload fault, never the custody channel's).
OUTPUT_CALL_PATHS = frozenset({OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH})
OUTPUT_CONTENT_REFUSALS = frozenset(
    {
        "output_rejected",
        "chunk_conflict",
        "chunk_integrity_mismatch",
        "chunk_out_of_range",
        "integrity_mismatch",
        "invalid_chunk",
        "output_cap",
        "output_undeclared_or_oversize",
        "upload_mismatch",
        "chunk_budget_exhausted",
    }
)
CONTENT_REFUSALS = OUTPUT_CONTENT_REFUSALS | {"operation_consumed"}
# ADR 0315 (B4): the per-frame workload connection counters and their stored columns.
# ``input_cut_off`` counts only the cut-off replies to input calls (manifest or range), the
# only ones that are stall evidence for an incomplete input pull.
CONNECTION_COLUMNS = dict(
    bound="workload_conn_bound",
    served="workload_conn_served",
    cut_off="workload_conn_cut_off",
    input_cut_off="workload_conn_input_cut_off",
)
WORKLOAD_PATHS = frozenset(
    {
        "/v1/workload/begin-once",
        "/v1/workload/output",
        "/v1/workload/input",
        OUTPUT_PLAN_PATH,
        OUTPUT_CHUNK_PATH,
        FAILED_PATH,
    }
)


# Lane 6: SQL for the first-running backdate when no poll positively saw nothing running
# (``last_unseen_at`` NULL). Two parameters: now - admission gap, twice. No start can have been
# sent before the start admission, so it is the earlier of the two; it only ever charges more.
# A legacy start_admitted_at of 0 (bound before that column existed) is no lower bound.
_NO_UNSEEN_BACKDATE = "MIN(?,COALESCE(NULLIF(start_admitted_at,0),?))"
# Lane 6: on the first latch only, accrual is accounted from the backdated first-running instant
# (``_account`` accrues from ``accounted_at``, which passes before the sighting already moved past
# it; nothing accrues before the first run, so moving it back only charges the backdated time).
# Two parameters, as in _NO_UNSEEN_BACKDATE.
_ACCOUNT_FROM_BACKDATE = (
    "accounted_at=CASE WHEN first_running_at IS NULL THEN "
    f"MIN(accounted_at,COALESCE(last_unseen_at,{_NO_UNSEEN_BACKDATE})) ELSE accounted_at END"
)
# Lane 6: on the first latch only, the running cap starts as early as a running-cadence poll
# would have seen it: shifted back by how much the interval since the last unseen poll exceeded
# RUNNING_POLL_SECONDS (at most 30 s; 0 with no unseen poll or once accrual already started).
# One parameter: now. Assignments in one UPDATE read the row's old values.
_CAP_START_SHIFT = (
    "(CASE WHEN first_running_at IS NULL AND last_unseen_at IS NOT NULL THEN "
    f"MIN(MAX(0,?-last_unseen_at-{RUNNING_POLL_SECONDS}),30) ELSE 0 END)"
)


def _positively_not_running(observation):
    """True only when the read shows nothing can be running yet: a single
    pre-start instance, or a pending/stopped group with no instances."""
    instances = observation.get("instances") or []
    if instances:
        return all(i.get("state") in PRE_START for i in instances)
    return observation.get("state") in {"pending", "stopped"}


_COUNT_KEYS = {"allocating_count", "creating_count", "running_count", "stopping_count"}
_UNPLACED_COUNT_KEYS = {"allocating_count", "creating_count"}


def _placed(instance):
    """A listed instance is placed once it is past ``allocating`` or already names its machine
    (consistent with ``_provider`` and the workload binding: a container may call in while the API
    still says ``allocating``). Conservative for billing: Salad does not bill allocating time."""
    return instance.get("state") != "allocating" or bool(instance.get("machine_id"))


def _instance_count(observation):
    """How many instances the group lists that Salad has assigned a machine to (one still pulling
    its image included). An instance with no ``machine_id`` (allocating or creating) has no
    machine, and a group-level ``running`` with only such instances is not an allocation. Counts
    without an instance list cannot name a machine, so only running and stopping counts are
    evidence there. None when the read does not say completely (the deadline then never fires)."""
    instances = observation.get("instances")
    if instances:
        return sum(1 for i in instances if i.get("machine_id"))
    counts = observation.get("instance_status_counts")
    if (
        observation.get("instance_counts_complete", True) is True
        and type(counts) is dict
        and set(counts) == _COUNT_KEYS
        and all(type(v) is int and v >= 0 for v in counts.values())
    ):
        return sum(v for k, v in counts.items() if k not in _UNPLACED_COUNT_KEYS)
    if instances == []:
        # The instance list itself was read and is empty (a CPU group may omit its counts): that
        # is positive evidence of no machine, not an adapter that cannot say.
        return 0
    return None


def _machine_ids(observation):
    """Machines the listed instances are assigned to; None when no instance list was read."""
    instances = observation.get("instances")
    if type(instances) is not list:
        return None
    return tuple(i["machine_id"] for i in instances if type(i.get("machine_id")) is str)


def _no_placed_instance(observation):
    """True only when complete counts show nothing placed: none running, creating or stopping
    (only allocating, or empty). A group-level ``running`` status is then not a running machine."""
    instances = observation.get("instances")
    if instances:
        return not any(_placed(i) for i in instances)
    counts = observation.get("instance_status_counts")
    return (
        observation.get("instance_counts_complete", True) is True
        and type(counts) is dict
        and set(counts) == _COUNT_KEYS
        and all(type(v) is int and v >= 0 for v in counts.values())
        and not any(v for k, v in counts.items() if k != "allocating_count")
    )


def _group_started(observation):
    """True once the group is no longer the created-but-stopped one (it was started).

    A fresh autostart=false group answers ``pending`` while its create settles, before it
    reaches ``stopped``; that transient is not start evidence. The clock only starts on a
    non-stopped read that also reports no pending change, so a poll that lands inside the
    create-settle window (or one that cannot say) never starts it (fail closed: the
    deadline is only delayed)."""
    state = observation.get("state")
    if state is None:
        return None
    if state == "stopped":
        return False
    return observation.get("pending_change") is False


def _running(observation):
    """An instance runs: one listed as running, or the group reports running while its complete
    counts do not say nothing is placed. A started group with no capacity reports ``running`` with
    only allocating (or no) instances; that is no machine and no billing, so it is not running."""
    if any(i.get("state") == "running" for i in observation.get("instances") or []):
        return True
    return observation.get("state") == "running" and not _no_placed_instance(observation)


def _instance_running(observation):
    """True when a machine itself runs: a listed instance in ``running``, or (no instance list was
    read) a positive ``running_count`` while the group says ``running``; a group whose counts
    cannot be read stays fail closed. A group ``running`` over a still creating/downloading
    instance is accrual-conservative (``_running``) but is not the workload running, so it must
    not start the running cap (an image pull is not the declared run)."""
    instances = observation.get("instances") or []
    if instances:
        return any(i.get("state") == "running" for i in instances)
    if observation.get("state") != "running":
        return False
    counts = observation.get("instance_status_counts")
    if (
        observation.get("instance_counts_complete", True) is True
        and type(counts) is dict
        and set(counts) == _COUNT_KEYS
        and all(type(v) is int and v >= 0 for v in counts.values())
    ):
        return counts["running_count"] > 0
    return not _no_placed_instance(observation)


FRAME_RECORD_SCHEMA = """
CREATE TABLE IF NOT EXISTS frame_records (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS frame_records_by_reservation ON frame_records(reservation, sequence);
CREATE TRIGGER IF NOT EXISTS frame_records_no_update BEFORE UPDATE ON frame_records
BEGIN SELECT RAISE(ABORT, 'frame_records is append-only'); END;
CREATE TRIGGER IF NOT EXISTS frame_records_no_delete BEFORE DELETE ON frame_records
BEGIN SELECT RAISE(ABORT, 'frame_records is append-only'); END;
"""
FRAME_VERDICTS = ("open", "stopped", "reconciled", "absent")
# Reconciliation reason codes that prove a create never existed (verdict ``absent``). A closed
# set: only these exact codes map to ``absent``, never a substring of a free-text reason.
REASON_LOST_CREATE_ABSENT = "lost_create_absent"
REASON_CREATE_REJECTED_ABSENT = "create_rejected_absent"
REASON_OPERATOR_LOST_CREATE_ABSENT = "operator_lost_create_absent"
REASON_NEVER_READY_ABSENT = "never_ready_absent"
# ADR 0288: the lost-create resolution kind of the guardian's held close.
UNCONFIRMED_HELD_KIND = "unconfirmed_deadline_held"
# Control's proof that it holds no create or start claim for an operation (a closed set). It is
# a request, never evidence: the guardian still needs its own exact-name 404 and complete
# project-list reads to release the frame (``release_unclaimed``).
UNCLAIMED_PROOF = "no_create_or_start_claim"
UNCLAIMED_REASONS = frozenset({"reconcile_unclaimed", "auto_unclaimed_close"})
UNCLAIMED_SOURCE = "control_unclaimed"
# Most blocking frames a fence refusal names (names and closed tokens only).
FENCE_BLOCKERS_MAX = 8
# A locked or busy service database (a reader or writer holding it past the busy timeout) must
# not fail frames closed nor kill the guardian: the pass is journaled, the loop reads unready
# (admission stays closed) and the next pass retries after a bounded backoff. A lock that
# persists this many passes in a row raises, so the process exits visibly.
DB_BUSY_PASS_LIMIT = 20
DB_BUSY_BACKOFF_SECONDS = 0.5
DB_BUSY_BACKOFF_MAX_SECONDS = 5.0
DB_BUSY_REASON = "guardian_db_busy"
# Startup attempts of the service build before a busy/locked database counts as a failure.
DB_BUSY_STARTUP_ATTEMPTS = 20
_BUSY_CODES = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED (extended codes keep the low byte)
_BUSY_PREFIXES = ("database is locked", "database table is locked", "database is busy")


def is_db_busy(error):
    """True only for a sqlite busy/locked error: by error code, else by the message class."""
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is int:
        return code & 0xFF in _BUSY_CODES
    return str(error).lower().startswith(_BUSY_PREFIXES)


class GuardianDbBusyLimit(RuntimeError):
    """The service database stayed busy/locked for ``DB_BUSY_PASS_LIMIT`` loop passes in a row."""


def open_with_retry(build, *, attempts=DB_BUSY_STARTUP_ATTEMPTS, sleep=None):
    """Build the service, retrying only a busy/locked database; any other failure raises at once.

    Startup still fails for genuine prerequisite failures (configuration, credentials, TLS,
    socket), not because a reader held the database for a moment. A lock that outlasts every
    attempt raises the last error. A failed build closes its own connections."""
    sleep = time.sleep if sleep is None else sleep
    for attempt in range(1, attempts + 1):
        try:
            return build()
        except sqlite3.OperationalError as error:
            if not is_db_busy(error) or attempt == attempts:
                raise
            sleep(min(DB_BUSY_BACKOFF_SECONDS * attempt, DB_BUSY_BACKOFF_MAX_SECONDS))


ABSENT_REASONS = frozenset(
    {
        REASON_LOST_CREATE_ABSENT,
        REASON_CREATE_REJECTED_ABSENT,
        REASON_OPERATOR_LOST_CREATE_ABSENT,
        REASON_NEVER_READY_ABSENT,
    }
)
# ADR 0238: REASON_OPERATOR_LOST_CREATE_HELD (a partial-list attestation after a ``ready``) is
# deliberately not in ABSENT_REASONS: its verdict is ``reconciled``, never ``absent``.
assert REASON_OPERATOR_LOST_CREATE_HELD not in ABSENT_REASONS


def frame_verdict(status, reason):
    """The frame verdict for a guardian status: ``stopped``, ``reconciled`` or ``absent`` (a
    create proven never to have existed), else ``open``. Nothing else is terminal."""
    if status == "stopped":
        return "stopped"
    if status == "reconciled":
        return "absent" if reason in ABSENT_REASONS else "reconciled"
    return "open"


def liveness_bounds(
    max_open_billable_frames, heartbeat_silence_seconds, missed_poll_seconds, read_concurrency=1
):
    """ADR 0238: the (heartbeat silence, missed poll) bounds for ``max_open_billable_frames``.

    Heartbeat silence defaults to the admitted pass gap for that frame count
    (unseen_run_gap_seconds): heartbeats are answered between frames, so the start-to-start gap
    bounds it. The missed poll is judged per frame, and frame rotation lets one frame's ticks be
    up to about twice that gap apart, so it defaults to frame_tick_interval_seconds. A configured
    bound below its floor (the same default), above liveness_bound_max_seconds for the frame count
    (LIVENESS_BOUND_MAX_SECONDS for counts 1..4), or not a finite
    number is refused with a closed message naming it (the guardian then refuses to start): a
    slow healthy pass must never read as a silent controller or a missed poll.

    Concurrent frame reads (ADR 0349) lower both defaults with the gap; the ceiling stays."""
    gap = concurrent_run_gap_seconds(max_open_billable_frames, read_concurrency)
    bounds = []
    for name, value, floor, refusal in (
        ("heartbeat_silence", heartbeat_silence_seconds, gap, "_below_pass_gap"),
        (
            "missed_poll",
            missed_poll_seconds,
            frame_tick_interval_seconds(max_open_billable_frames, read_concurrency),
            "_below_frame_interval",
        ),
    ):
        if value is None:
            value = floor
        if type(value) not in {int, float} or not math.isfinite(value):
            raise ValueError("invalid_" + name + "_seconds")
        if value < floor:
            raise ValueError(name + refusal)
        if value > liveness_bound_max_seconds(max_open_billable_frames):
            raise ValueError("invalid_" + name + "_seconds")
        bounds.append(float(value))
    return tuple(bounds)


# Bounded restart resume (ADR 0242). A restart of this service keeps a frame armed (out of
# stop-only recovery) only when the outage since the last persisted loop pass is at most
# ``restart_resume_seconds`` (0..600; 0 turns it off: every frame is stop-only, as before), and
# the frame's own rules (heartbeat, poll, deadline) still hold with the outage counted, and the
# frame needs no state that died with the process. The guardian configuration's default is
# DEFAULT_RESTART_RESUME_SECONDS; the constructor's own default is 0 (a direct embedding keeps
# the stop-only restart unless it asks).
DEFAULT_RESTART_RESUME_SECONDS = 120
MAX_RESTART_RESUME_SECONDS = 600
# The persisted liveness (``service_state`` row ``alive_at``) is written at most this often: a
# stale value only overstates an outage, so the throttle can only refuse a resume.
ALIVE_WRITE_SECONDS = 1.0
# A frame resumes at most this many times: what a restart loses in memory (exit-watch read
# counters, retry schedules) is then reset a bounded number of times, never without limit.
MAX_RESTART_RESUMES_PER_FRAME = 3
RESTART_RESUMED_KIND = "guardian_restart_resumed"


def validate_service_parameters(
    *,
    allocation_deadline_seconds=DEFAULT_ALLOCATION_SECONDS,
    provisioning_deadline_seconds=None,
    heartbeat_silence_seconds=None,
    missed_poll_seconds=None,
    max_open_billable_frames=1,
    total_cap_cents=None,
    max_prestart_rebinds=3,
    prestart_read_deadline_seconds=DEFAULT_PRESTART_READ_DEADLINE_SECONDS,
    restart_resume_seconds=0,
    group_label=None,
    first_call_deadline_seconds=DEFAULT_FIRST_CALL_SECONDS,
    salad_requests_per_minute=DEFAULT_REQUESTS_PER_MINUTE,
    custody_observation_max_age_seconds=0,
    frame_read_concurrency=1,
):
    """Refuse (ValueError, a closed message naming the setting) a service parameter out of range.

    The one validator of SaladSafetyService.__init__ and of the config check, so both agree.
    Returns the provisioning deadline with its default resolved.
    """
    # Allocation deadline (60..3600 seconds, default 600): a container group that gets no instance
    # by then is cancelled as ``allocation_timeout`` instead of burning the whole route window. It
    # never moves the route deadline, run cap or total cap.
    if (
        type(allocation_deadline_seconds) is not int
        or not MIN_ALLOCATION_SECONDS <= allocation_deadline_seconds <= MAX_ALLOCATION_SECONDS
    ):
        raise ValueError("invalid_allocation_deadline")
    # Provisioning bound (seconds from arming, 120..7200, never below the allocation deadline): a
    # group never placed, never seen running and never served by custody is cancelled as
    # ``allocation_timeout`` by then, whatever its reads said. Default: the route window's
    # provisioning allowance (or the allocation deadline when that is longer).
    if provisioning_deadline_seconds is None:
        provisioning_deadline_seconds = max(
            SALAD_PROVISIONING_ALLOWANCE_SECONDS, allocation_deadline_seconds
        )
    if (
        type(provisioning_deadline_seconds) is not int
        or not MIN_PROVISIONING_SECONDS <= provisioning_deadline_seconds <= MAX_PROVISIONING_SECONDS
        or provisioning_deadline_seconds < allocation_deadline_seconds
    ):
        raise ValueError("invalid_provisioning_deadline")
    # ADR 0299: first-call deadline (seconds from the first read that showed a machine assigned,
    # 300..3600, default 900; None turns it off): an assigned container that has begun no custody
    # work by then is stopped as ``start_silent``. It only adds an earlier stop.
    if first_call_deadline_seconds is not None and (
        type(first_call_deadline_seconds) is not int
        or not MIN_FIRST_CALL_SECONDS <= first_call_deadline_seconds <= MAX_FIRST_CALL_SECONDS
    ):
        raise ValueError("invalid_first_call_deadline")
    # ADR 0041 resolved question 4b: an operator setting, an integer from 1 to
    # MAX_OPEN_BILLABLE_FRAMES_LIMIT (bool refused).
    # Every per-frame invariant holds per frame; the total cap is checked in aggregate with
    # the insert, and the unseen-run gap grows with the number of frames a pass may read.
    if (
        type(max_open_billable_frames) is not int
        or not 1 <= max_open_billable_frames <= MAX_OPEN_BILLABLE_FRAMES_LIMIT
    ):
        raise ValueError("invalid_max_open_billable_frames")
    # ADR 0349: 1 (default, the serial pass) to FRAME_READ_CONCURRENCY_LIMIT, restart-only. It
    # takes effect only above four frames (``effective_read_concurrency``).
    if (
        type(frame_read_concurrency) is not int
        or not 1 <= frame_read_concurrency <= FRAME_READ_CONCURRENCY_LIMIT
    ):
        raise ValueError("invalid_frame_read_concurrency")
    liveness_bounds(
        max_open_billable_frames,
        heartbeat_silence_seconds,
        missed_poll_seconds,
        frame_read_concurrency,
    )
    if total_cap_cents is not None and (
        type(total_cap_cents) is not int or not 1 <= total_cap_cents <= 1_000_000
    ):
        raise ValueError("invalid_total_cap")
    # The guardian applies the same two rules to its own copy (salad_guardian.SaladGuardian).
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
    if (
        type(restart_resume_seconds) is not int
        or not 0 <= restart_resume_seconds <= MAX_RESTART_RESUME_SECONDS
    ):
        raise ValueError("invalid_restart_resume_seconds")
    # Optional operator name of this guardian among several on one Salad organization. It names
    # the guardian (control routes its reads by who holds a reservation; deploy-check refuses
    # two guardians with one label); it never widens what the guardian may act on, which stays
    # exactly the groups of its own reservations.
    if group_label is not None and (
        type(group_label) is not str or not GROUP_LABEL_PATTERN.fullmatch(group_label)
    ):
        raise ValueError("invalid_group_label")
    # v0.150.0: the guardian's own Salad requests a minute (30..220, default 150), restart-only.
    validate_requests_per_minute(salad_requests_per_minute)
    # v0.150.0 lane 7: custody calls answered from the loop's last observation (0 turns it off).
    if (
        type(custody_observation_max_age_seconds) not in {int, float}
        or not math.isfinite(custody_observation_max_age_seconds)
        or not 0 <= custody_observation_max_age_seconds <= MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS
    ):
        raise ValueError("invalid_custody_observation_max_age")
    return provisioning_deadline_seconds


GROUP_LABEL_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class _FrameRead:
    """One provider read made ahead of its frame's turn (ADR 0349). Its thread writes ``result``
    or ``error`` and then ``done``; the loop thread looks at them only once ``done``."""

    __slots__ = ("provider_id", "began", "result", "error", "done")

    def __init__(self, provider_id, began, error=None):
        self.provider_id, self.began = provider_id, began
        self.result, self.error, self.done = None, error, error is not None


class SaladSafetyService(ContainerExitWatch):
    """Single-thread service owns all SQLite connections and guardian execution."""

    def __init__(
        self,
        directory,
        *,
        organization_ids,
        resolver,
        reference,
        version,
        destination,
        verifier=None,
        transport_factory=SaladHTTPTransport,
        clock=time.time,
        total_cap_cents=None,
        control_origin=None,
        control_opener=None,
        allocation_deadline_seconds=DEFAULT_ALLOCATION_SECONDS,
        max_open_billable_frames=1,
        max_prestart_rebinds=3,
        prestart_read_deadline_seconds=DEFAULT_PRESTART_READ_DEADLINE_SECONDS,
        provisioning_deadline_seconds=None,
        heartbeat_silence_seconds=None,
        missed_poll_seconds=None,
        restart_resume_seconds=0,
        group_label=None,
        busy_timeout_seconds=5.0,
        first_call_deadline_seconds=DEFAULT_FIRST_CALL_SECONDS,
        salad_requests_per_minute=DEFAULT_REQUESTS_PER_MINUTE,
        custody_observation_max_age_seconds=0,
        frame_read_concurrency=1,
        request_ledger=None,
    ):
        # Named, validated settings, one validator shared with ``--check-config``: see
        # validate_service_parameters for each range.
        provisioning_deadline_seconds = validate_service_parameters(
            allocation_deadline_seconds=allocation_deadline_seconds,
            provisioning_deadline_seconds=provisioning_deadline_seconds,
            max_open_billable_frames=max_open_billable_frames,
            total_cap_cents=total_cap_cents,
            max_prestart_rebinds=max_prestart_rebinds,
            prestart_read_deadline_seconds=prestart_read_deadline_seconds,
            heartbeat_silence_seconds=heartbeat_silence_seconds,
            missed_poll_seconds=missed_poll_seconds,
            restart_resume_seconds=restart_resume_seconds,
            group_label=group_label,
            first_call_deadline_seconds=first_call_deadline_seconds,
            salad_requests_per_minute=salad_requests_per_minute,
            custody_observation_max_age_seconds=custody_observation_max_age_seconds,
            frame_read_concurrency=frame_read_concurrency,
        )
        self.first_call_deadline_seconds = first_call_deadline_seconds
        # ADR 0349: ``request_ledger`` also counts the executor's requests on the same key.
        self.limiter = SaladLimiter(salad_requests_per_minute, shared=request_ledger)
        self.limiter_sleep, self.limiter_monotonic = time.sleep, time.monotonic
        # Lane 7: reservation -> last successful provider observation (memory only, so a restart
        # reads fresh); used only while the setting is above 0 (``_custody_cache_hit``).
        self.custody_observation_max_age_seconds = custody_observation_max_age_seconds
        self._observations = {}
        self.monotonic = time.monotonic
        self._custody_minutes = {}  # minute start -> {"cached", "fresh", "fresh_final"}
        # ADR 0305: set only when the config names a ``tunables_file``; then the capacity answer
        # shows the value in force and its source. None: today's answer, unchanged.
        self.tunables_report = None
        self.group_label = group_label
        # ADR 0238: liveness clocks sized to the admitted pass gap for the frame count.
        self.heartbeat_silence_seconds, self.missed_poll_seconds = liveness_bounds(
            max_open_billable_frames,
            heartbeat_silence_seconds,
            missed_poll_seconds,
            frame_read_concurrency,
        )
        self.restart_resume_seconds = restart_resume_seconds
        self.allocation_deadline_seconds = allocation_deadline_seconds
        self.provisioning_deadline_seconds = provisioning_deadline_seconds
        self.max_open_billable_frames = max_open_billable_frames
        self.frame_read_concurrency = effective_read_concurrency(
            max_open_billable_frames, frame_read_concurrency
        )
        # Concurrent reads (loop thread only, except where noted): the batch's finished reads by
        # reservation, the read threads still alive, polls planned but not yet sent, and when the
        # read now being judged began (None: it was made just now, on this thread).
        self._frame_reads = {}
        self._frame_read_threads = []
        self._planned_polls = 0
        self._read_began = None
        self.unseen_run_gap_seconds = concurrent_run_gap_seconds(
            max_open_billable_frames, frame_read_concurrency
        )
        # What admission, backdated accrual and begin-once charge: the pass gap for counts 1..4,
        # the per-frame tick interval above them (admission_gap_seconds).
        self.admission_gap_seconds = admission_gap_seconds(
            max_open_billable_frames, frame_read_concurrency
        )
        self.total_cap_cents = total_cap_cents
        # Optional: where the guardian pulls input snapshots from (loopback HTTP or HTTPS).
        self.inputs = (
            GuardianInputs(
                control_origin,
                opener=control_opener,
                clock=clock,
                fetch_timeout=INPUT_CONTROL_FETCH_SECONDS,
                fetch_budget=alarm_budget,
            )
            if control_origin
            else None
        )
        root = Path(directory)
        self.clock, self.resolver = clock, resolver
        self.organization_ids, self.reference, self.version = organization_ids, reference, version
        self.destination, self.transport_factory = destination, transport_factory
        self.jwt = verifier or SaladWorkloadJWT(clock=clock)
        # v0.150.0: memory-only count of this guardian's own Salad requests, labelled with a
        # closed purpose per thread (``_calling``); it never changes a request or result.
        self.call_stats = SaladCallStats(clock())
        self._purpose = threading.local()
        # v0.150.0: one kept-open connection for the loop thread's Salad GETs (off-loop daemon
        # reads are refused by the session and keep fresh connections).
        self.provider_session = ProviderSession()
        self._stops_sent = 0  # stop requests attempted (v0.150.0 R1: the pass-shape rule)
        if (
            type(busy_timeout_seconds) not in {int, float}
            or not math.isfinite(busy_timeout_seconds)
            or not 0 < busy_timeout_seconds <= 60
        ):
            raise ValueError("busy_timeout_seconds")
        self.custody = SaladCustody(root / "custody.db", clock=clock)
        self.db = self.guardian = None
        try:
            # An explicit busy timeout: a reader holding the file delays a write at most this long.
            self.db = private_database(root / "service.db", timeout=busy_timeout_seconds)
            self._prepare_database()
            self._alive_written = None
            # Read before anything this process does; a frame named here may stay armed.
            outage, candidates = self._restart_candidates()
            try:
                self.guardian = SaladGuardian(
                    root / "guardian.db",
                    custody=self.custody,
                    observe=self._observe,
                    stop=self._stop,
                    clock=clock,
                    allocation_seconds=allocation_deadline_seconds,
                    provisioning_seconds=provisioning_deadline_seconds,
                    first_call_seconds=first_call_deadline_seconds,
                    custody_started=self._custody_started,
                    custody_work_started=self._custody_work_started,
                    max_prestart_rebinds=max_prestart_rebinds,
                    prestart_read_deadline_seconds=prestart_read_deadline_seconds,
                    service_stop_cause=self._recorded_stop_cause,
                    # The guardian narrows these to the operations whose own rules still hold.
                    resume_operations=frozenset(op for op in candidates.values() if op is not None),
                )
            except BaseException as error:
                # No guardian: nothing resumes, every frame is stop-only, as before. A locked
                # database is retried by ``open_with_retry``, which reads the candidates again:
                # settling here would leave that attempt none.
                if not is_db_busy(error):
                    self._restart_settle(outage, set())
                raise
            # A bound candidate resumes only if the guardian kept its assignment armed; an
            # unbound one (no create was ever admitted) has nothing for the guardian to keep.
            self.restart_resumed = frozenset(
                reservation
                for reservation, operation in candidates.items()
                if operation is None or operation in self.guardian.resumed
            )
            self._restart_settle(outage, self.restart_resumed)
        except BaseException:
            # A failed build (e.g. a database locked at startup) closes its own connections, so
            # ``open_with_retry`` never leaks one per attempt.
            self._close_partial()
            raise
        self.db_busy_streak = 0
        self.busy_unjournaled = []
        self.busy_sleep = time.sleep
        self.loop_at = None
        # Real-time pacing for bounded rate-read retries (tests may replace both).
        # Idempotent-read retries sleep a jittered share of the backoff (never longer than it,
        # so the window arithmetic above still holds); tests replace ``retry_sleep`` to see
        # the exact backoff.
        self.retry_sleep, self.retry_monotonic = self._jittered_sleep, time.monotonic
        # Per loop pass: read kind -> start of that kind's retry window (None outside a pass).
        self.retry_windows = None
        # ADR 0298: service-level health of this guardian's Salad reads (never per frame).
        self.provider_read_last_success = None
        self.provider_read_consecutive_failures = 0
        self.provider_read_failure_times = []
        # Diagnostic writes (read failures, workload refusals) that themselves failed.
        self.diagnostic_write_failures = 0
        # ADR 0315 (B4): guardian-wide HTTPS connection counters for this process (never a
        # token, address or body): accepted, failed in the TLS handshake, and dropped at the
        # header alarm before dispatch (no frame can be known yet for either of the last two).
        # B5: also workload calls refused at the token pre-check (the Salad identity token did
        # not parse, verify or was expired), before any frame is known.
        self.https_connections = dict(
            accepted=0, handshake_failed=0, header_alarm_drops=0, identity_precheck_refused=0
        )
        # The frame the current workload call was bound to (served/cut-off attribution) and,
        # per frame first bound in this process, the header-drop count at that moment.
        self._reply_reservation = None
        # ADR 0328: whether the output call now being handled was already counted late.
        self._output_call_late = False
        self._header_drops_at_bind = {}
        # Per-frame connection counts (and the first bind time) not yet written; flushed once
        # per loop pass (``flush_workload_connections``), merged into status until then.
        self._conn_pending = {}
        # ADR 0293: when the loop last attended its HTTPS listener (the end of a drain, or a
        # drain point skipped because the pass's budget was spent; None before any), and the
        # contiguous unattended seconds before the drain now running (None outside a drain).
        self._https_attended_at = None
        self._https_unattended_seconds = None
        # Requests the drain now running has finished: only its first may be recorded late.
        self._https_drain_served = 0
        self.next_poll = {}
        # Lane 6: when each frame was last actually ticked, which frames are on the slow
        # pre-start cadence, and when this process first saw each frame stopping.
        self._polled_at = {}
        self._slow_poll = set()
        self._stop_intent_at = {}
        # Not a setting: the pre-start cadence (a test harness may pin it to the running one).
        self.prestart_poll_seconds = PRESTART_POLL_SECONDS
        # The one system-events read per stopped operation runs off the loop thread.
        self._start_events_done = []
        self._start_events_threads = []
        # ADR 0262: redacted stage-output diagnostics (never evidence) in the private state dir.
        self._diagnostics_dir = root / "diagnostics"
        self._init_exit_watch()
        self.next_close_check = {}
        self.next_rate = {}
        # Shared published prices: _price_key(row) -> (price, observed_at) (PRICE_SHARE_SECONDS).
        self._shared_prices = {}
        # A failed refresh, kept for the frame whose read it was: reservation -> (when,
        # transient) (replayed once by that frame's next ``_rate``, as if it had read).
        self._refresh_refusals = {}
        self.next_absence = {}
        self._absence_reads_left = LOST_CREATE_READS_PER_PASS
        # ADR 0228: this pass's shared project group lists, keyed (organization, project), and
        # when the pass started (absence reads stop at ABSENCE_PASS_BUDGET_SECONDS).
        self._pass_lists = {}
        self._pass_started = None
        self.list_reads = 0  # list reads made by this process (diagnostic, load tests)
        self._pass_count = 0
        # Bound frames whose guardian stopped or reconciled them, already closed by one loop
        # pass of this process: later passes skip them (in memory; a restart re-reads each once).
        self._closed_frames = set()
        # ADR 0238: bound frames seen final (guardian ``stopped``/``reconciled``, never re-armed):
        # their frozen accrual is summed without accounting or a guardian read (``_committed``).
        self._final_bound = set()
        # Settled never-bound (lost-create-closed) frames, in memory, each kept with the
        # resolution record it was judged on: a frame whose row no longer carries that exact
        # unbound resolution (voided, re-resolved, bound) drops out at the next cheap check.
        #   * ``_writers_closed``: custody writers closed by this process (a closed scope never
        #     reopens: ``SaladCustody.register`` refuses it), so ``close_writers`` is not redone.
        #   * ``_idle_never_bound``: when the loop next has work on the frame (its watch read
        #     due; ``math.inf`` once the watch has ended). Passes before then skip it.
        #   * ``_final_never_bound``: ``_committed``'s cached term, ``(resolution, hold, until)``:
        #     the frame's frozen accrual (read from the summing query itself) or, while the watch
        #     holds its cap, ``max(accrued, hold)``, until ``until`` (the watch's end,
        #     ``math.inf`` for a hold floor or once the hold has ended). No row read, no
        #     accounting, no write while that exact resolution stands.
        self._writers_closed = {}
        self._idle_never_bound = {}
        self._final_never_bound = {}
        self._pass_idle = {}
        # ADR 0238: IPC drained between frames. ``ipc_drain`` is installed by ``serve`` (None:
        # no listener, nothing to drain); the pass's IPC time and calls bound the drain.
        self.ipc_drain = None
        self._pass_ipc_seconds = 0.0
        self._pass_ipc_calls = 0
        # Unix calls served in this pass and their time (the unix share, judged on its own), and
        # the time of its first HTTPS request (the old one-request slot, recorded but not
        # charged; None while unused). The pass's IPC time and calls cover both channels.
        self._pass_unix_calls = 0
        self._pass_unix_seconds = 0.0
        self._pass_https_slot_seconds = None
        # ADR 0238: pass-time metrics for guardian health (seconds; None before a pass).
        self.last_pass_seconds = None
        self.last_pass_gap_seconds = None
        self.max_pass_gap_seconds = None
        self.passes_over_gap = 0
        self.last_over_gap = None
        self._last_pass_start = None
        # ADR 0238: per-frame tick-to-tick intervals (frame rotation can stretch one frame's
        # interval to about two pass gaps); the start-to-start pass gap never shows that.
        self._frame_ticks = {}
        self.last_pass_max_frame_tick_seconds = None
        self.max_frame_tick_seconds = None
        self.frame_ticks_over_bound = 0
        self.last_pass_open_frames = None
        # Exact-name reads of never-bound recovering frames in the needs-operator state: when the
        # next is due, and the current backoff (ADR 0238; in memory, a restart reads at once).
        self.next_name_read = {}
        self._name_read_backoff = {}
        self._absence_unconfirmed_reason = None

    def _prepare_database(self):
        """Create or additively upgrade the service schema (``self.db`` is open)."""
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS reservations (
                reservation TEXT PRIMARY KEY, operation TEXT UNIQUE, tenant TEXT,
                project TEXT, proposal TEXT, binding TEXT, deadline REAL,
                heartbeat REAL, provider_id TEXT, allocation TEXT, machine TEXT,
                begun INTEGER DEFAULT 0, output INTEGER DEFAULT 0,
                recovery INTEGER DEFAULT 0, seen_running INTEGER DEFAULT 0);
        """)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(reservations)")}
        if "routing_package" not in columns:
            self.db.execute("ALTER TABLE reservations ADD COLUMN routing_package TEXT")
        if "route_id" not in columns:
            self.db.execute("ALTER TABLE reservations ADD COLUMN route_id TEXT")
        if "runtime_package" not in columns:
            self.db.execute("ALTER TABLE reservations ADD COLUMN runtime_package TEXT")
        if "allocation_uncertain" not in columns:
            self.db.execute(
                "ALTER TABLE reservations ADD COLUMN allocation_uncertain INTEGER DEFAULT 0"
            )
        for name, declaration in {
            "rate": "TEXT",
            "rate_at": "REAL",
            "accrued_cents": "TEXT DEFAULT '0'",
            "accounted_at": "REAL",
            "cost_cap": "INTEGER",
            "budget_fenced": "INTEGER DEFAULT 0",
            "rate_unknown": "INTEGER DEFAULT 1",
            "escalation": "INTEGER DEFAULT 0",
            "budget_binding": "TEXT",
            "reconciled_attestation": "TEXT",
            "first_running_at": "REAL",
            "last_unseen_at": "REAL",
            "seen_running_at": "REAL",
            # ADR 0226: an unconfirmed change of instance or machine identity (JSON: the read's
            # identity and when it was first and last seen); NULL when none is pending.
            "allocation_pending": "TEXT",
            # first_running_at was set by a group-level ``running`` read over an instance that was
            # not itself running (accrual only): it must not start the running cap.
            "accrual_only": "INTEGER DEFAULT 0",
            "running_seconds": "REAL",
            # Authenticated chunked-output requests charged before any provider read.
            "output_requests": "INTEGER DEFAULT 0",
            # Authenticated staged-input requests charged before any provider read.
            "input_requests": "INTEGER DEFAULT 0",
            # JSON record of a never-bound reservation resolved as lost-create absent.
            "lost_create_resolution": "TEXT",
            # JSON record of a create the trusted server reported as cleanly rejected.
            "create_rejection": "TEXT",
            # Last successful guardian "ready" admission (a create may follow it).
            "last_ready_at": "REAL",
            # A fast release was voided by a group seen under the name: never again.
            "create_rejection_voided": "INTEGER DEFAULT 0",
            # Published-rate reads that needed a bounded retry (receipt evidence only).
            "rate_read_retries": "INTEGER DEFAULT 0",
            # Group/instance reads that needed a bounded retry (receipt evidence only).
            "provider_read_retries": "INTEGER DEFAULT 0",
            # First closed cause with which this service put the frame into stop-only recovery
            # (SERVICE_STOP_CAUSES), written in the transaction that first set ``recovery``.
            "stop_cause": "TEXT",
            # Control said at reserve that this run is sealed (a holdout stage or a sealed
            # partition): its container log is never read or stored. Only ever set, never
            # cleared.
            "data_class_sealed": "INTEGER DEFAULT 0",
            # ADR 0228: first failure of the current run of failed late-group watch reads (None
            # after a successful one), and the named needs-operator watch state it leads to.
            "watch_failing_since": "REAL",
            "watch_needs_operator": "INTEGER DEFAULT 0",
            # ADR 0228: the receipt (JSON) of this frame's settled-group delete, once sent.
            "group_deleted": "TEXT",
            # Authenticated staged-input calls refused because this service's own fresh
            # provider read failed or timed out (``_workload``); only ever increases.
            "workload_read_failures": "INTEGER DEFAULT 0",
            # ADR 0315 amendment: authenticated input calls refused only because the platform's
            # own controller heartbeat was stale (answered 503); only ever increases (capped).
            "input_heartbeat_refusals": "INTEGER DEFAULT 0",
            # Whether the last refused bound-workload call (its binding matched this frame)
            # was such an input read failure: 1, or 0 for a refusal for any other reason;
            # NULL before any refusal. A later refusal for another reason resets it to 0.
            "last_refusal_read_failure": "INTEGER",
            # ADR 0293: the frame's own begin-once/retain calls the platform answered late
            # (served after an unattended listener stretch over WORKLOAD_CLIENT_TIMEOUT_SECONDS,
            # or refused on a stale heartbeat); only ever increases. With the time of the latest
            # one, and whether no later authenticated call was served on time since (1) or one
            # was (0). A later call whose wait is unknown clears nothing, so 1 approximates
            # "the frame's last authenticated call"; the lead window (360 s) bounds it.
            "workload_late": "INTEGER DEFAULT 0",
            # ADR 0315 (B4): workload calls authenticated and bound to this frame, of those the
            # replies fully written, and the replies cut off mid-write; capped, only increase.
            "workload_conn_bound": "INTEGER DEFAULT 0",
            "workload_conn_served": "INTEGER DEFAULT 0",
            "workload_conn_cut_off": "INTEGER DEFAULT 0",
            # Of the cut-off replies, those to input calls only (stall evidence for a pull).
            "workload_conn_input_cut_off": "INTEGER DEFAULT 0",
            # ADR 0315 (B5): when the first workload call was authenticated and bound to this
            # frame (set once); with ``seen_running_at`` it times the runtime's start-up
            # identity fetch, which never touches the guardian (the token comes from Salad's
            # instance metadata service inside the container).
            "first_bound_at": "REAL",
            "workload_late_at": "REAL",
            "workload_late_last": "INTEGER DEFAULT 0",
            # ADR 0328: authenticated output-plan/output-chunk calls of this frame the guardian
            # answered late on its own clock (``output_late``), of those the replies it could
            # not finish writing (``output_cut_off``), the time of the last such event before
            # any recorded stop, and the output calls refused for their content; capped, only
            # increase. ``workload_late`` (ADR 0293) is unchanged by any of them.
            "output_late": "INTEGER DEFAULT 0",
            "output_cut_off": "INTEGER DEFAULT 0",
            "output_trouble_at": "REAL",
            "output_content_refused": "INTEGER DEFAULT 0",
            # ADR 0328: when the last call was refused on a failed provider read
            # (``workload_read_failures``), and when the last call was refused for its content
            # (``CONTENT_REFUSALS``).
            "workload_read_failure_at": "REAL",
            "content_refusal_at": "REAL",
            # ADR 0328: when the workload's own failure report was first accepted (the frame's
            # first stop decision on that path; no ``stop_requested`` frame record is written
            # for it). Set once.
            "workload_failed_at": "REAL",
            # ADR 0293: the idempotency key of the begin-once that began this frame (NULL for a
            # keyless begin-once from an older runtime, which is never replayable).
            "begun_key": "TEXT",
            # ADR 0293: an authenticated legacy retain (``/v1/workload/output``) call reached this
            # frame at least once; only its first can be recorded late. Only ever set.
            "retain_attempted": "INTEGER DEFAULT 0",
            # ADR 0238: first unconfirmed lost-create absence attempt of a never-bound
            # recovering frame (None until one, and after a resolution), the named
            # needs-operator state its clock leads to, and the closed reason.
            "absence_unconfirmed_since": "REAL",
            "absence_needs_operator": "INTEGER DEFAULT 0",
            "absence_unconfirmed_reason": "TEXT",
            # ADR 0242: an input ticket was installed for this frame at least once. The ticket
            # and its served/refund budgets live in memory only, so such a frame never resumes
            # after a restart. Only ever set.
            "input_ticket_installed": "INTEGER DEFAULT 0",
            # ADR 0292: first "ready" admission of a frame that was already bound, the only
            # admission a provider start can follow. NULL: no start can have been sent, so a
            # stopped empty read is the created-but-never-started group, not a run that stopped
            # between two polls. Only ever set, never cleared or moved later.
            "start_admitted_at": "REAL",
        }.items():
            if name not in columns:
                self.db.execute(f"ALTER TABLE reservations ADD COLUMN {name} {declaration}")
                if name == "start_admitted_at":
                    # A frame bound before this column existed may already have been started:
                    # it keeps the old backdate (0 is no lower bound on it).
                    self.db.execute(
                        "UPDATE reservations SET start_admitted_at=0 WHERE provider_id IS NOT NULL"
                    )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events (sequence INTEGER PRIMARY KEY, "
            "reservation TEXT, operation TEXT, at REAL, kind TEXT, detail TEXT)"
        )
        # Never pruned, and read per reservation on every pass and status.
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS events_by_reservation "
            "ON events(reservation, kind, sequence)"
        )
        # Refused reserves (the open-billable-frame fence), kept apart from ``events`` so a
        # refusal never reads as evidence about a reservation.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS fence_refusals (sequence INTEGER PRIMARY KEY, "
            "reservation TEXT, operation TEXT, at REAL, open_frames INTEGER, frame_limit INTEGER)"
        )
        if "blockers" not in {
            r[1] for r in self.db.execute("PRAGMA table_info(fence_refusals)").fetchall()
        }:
            # The open frames that made the reserve a refusal (JSON, names and tokens only).
            self.db.execute("ALTER TABLE fence_refusals ADD COLUMN blockers TEXT")
        self.db.executescript(FRAME_RECORD_SCHEMA)
        # ADR 0242: this service's own liveness, one row written by loop passes.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS service_state (name TEXT PRIMARY KEY, value REAL)"
        )

    def _close_partial(self):
        """Close whatever a failed build opened; never raises over the build's own error."""
        session = getattr(self, "provider_session", None)
        if session is not None:
            session.discard()
        # ``guardian.close`` also releases its owner lock, which a startup retry must take again.
        for opened in (self.guardian, getattr(self.custody, "db", None), self.db):
            if opened is not None:
                try:
                    opened.close()
                except Exception:
                    pass

    def _restart_candidates(self):
        """ADR 0242, before the guardian opens: (outage seconds or None, {reservation: operation
        or None}) of the frames a restart may keep armed. Empty when resume is off, the
        persisted ``alive_at`` is missing, unreadable or in the future, or the outage passed
        ``restart_resume_seconds``: then every frame is stop-only, as before."""
        if self.restart_resume_seconds <= 0:
            return None, {}
        now = self.clock()
        try:
            found = self.db.execute(
                "SELECT value FROM service_state WHERE name='alive_at'"
            ).fetchone()
            alive_at = float(found[0])
            outage = now - alive_at
            if not (math.isfinite(outage) and 0 <= outage <= self.restart_resume_seconds):
                return None, {}
            self.db.row_factory = __import__("sqlite3").Row
            rows = [
                dict(row) for row in self.db.execute("SELECT * FROM reservations WHERE recovery=0")
            ]
        except Exception:
            return None, {}
        return outage, {
            row["reservation"]: row["operation"] if row["provider_id"] else None
            for row in rows
            if self._resumable_frame(row, now)
        }

    def _resumable_frame(self, row, now):
        """True only when nothing about the frame needs what died with the old process and
        every rule of ``_loop_frame`` still holds at ``now`` with the outage counted. Any doubt
        is False (the ordinary ``guardian_restart`` stop)."""
        try:
            if row["recovery"] or row["stop_cause"] is not None:
                return False
            # Persisted states that are stop-bound or still being settled: never resumed.
            if any(
                row[name]
                for name in (
                    "allocation_uncertain",
                    "budget_fenced",
                    "rate_unknown",
                    "watch_needs_operator",
                    # ADR 0238: the lost-create needs-operator clock is a recovering frame's.
                    "absence_needs_operator",
                    # The input ticket and its served/refund budgets were in memory only.
                    "input_ticket_installed",
                )
            ) or any(
                row[name] is not None
                for name in (
                    "allocation_pending",
                    "lost_create_resolution",
                    "create_rejection",
                    "group_deleted",
                    "absence_unconfirmed_since",
                    "absence_unconfirmed_reason",
                )
            ):
                return False
            # Unbound after a create admission: a create may have happened while no one
            # watched, and only the lost-create recovery may answer it.
            if not row["provider_id"] and row["last_ready_at"] is not None:
                return False
            heartbeat = float(row["heartbeat"])
            if not (
                heartbeat <= now
                # The configured silence bound (ADR 0238), exactly as ``_loop_frame`` applies it.
                and now - heartbeat < self.heartbeat_silence_seconds
                and now < self._stop_deadline(row)
            ):
                return False
            (resumes,) = self.db.execute(
                "SELECT count(*) FROM events WHERE reservation=? AND kind=?",
                (row["reservation"], RESTART_RESUMED_KIND),
            ).fetchone()
            return resumes < MAX_RESTART_RESUMES_PER_FRAME
        except Exception:
            return False

    def _restart_settle(self, outage, resumed):
        """One transaction: a resumed frame gets its ``guardian_restart_resumed`` event (with the
        outage); every other frame not in recovery gets ``guardian_restart`` as its first stop
        cause, and every frame but the resumed ones is in stop-only recovery."""
        now = self.clock()
        detail = None if outage is None else json.dumps({"outage_seconds": round(outage, 3)})
        with self.db:
            for name, operation in self.db.execute(
                "SELECT reservation, operation FROM reservations WHERE recovery=0"
            ).fetchall():
                if name in resumed:
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,?,?)",
                        (name, operation, now, RESTART_RESUMED_KIND, detail),
                    )
                else:
                    self._first_recovery_cause(name, "guardian_restart")
            names = sorted(resumed)
            self.db.execute(
                "UPDATE reservations SET recovery=1"
                + (f" WHERE reservation NOT IN ({','.join('?' * len(names))})" if names else ""),
                names,
            )

    def _note_alive(self, now):
        """Persist this service's liveness (ADR 0242), at most every ALIVE_WRITE_SECONDS. A
        failed write is a diagnostic only: a stale value can only refuse a later resume."""
        if self._alive_written is not None and 0 <= now - self._alive_written < ALIVE_WRITE_SECONDS:
            return
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO service_state(name,value) VALUES('alive_at',?) "
                    "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    (now,),
                )
            self._alive_written = now
        except Exception:
            self.diagnostic_write_failures += 1

    def close(self):
        self.provider_session.discard()
        self.guardian.close()
        self.custody.db.close()
        self.db.close()
        if self.limiter.shared is not None:
            self.limiter.shared.close()

    def _frame_note(self, reservation, kind, detail=None, *, once=False):
        """Append one row to the reservation's frame record. The caller owns the transaction.

        ``once`` skips a row of the same kind and detail already recorded, so a repeated
        observation never grows the record."""
        text = None if detail is None else json.dumps(detail, sort_keys=True)
        if (
            once
            and self.db.execute(
                "SELECT 1 FROM frame_records WHERE reservation=? AND kind=? AND detail IS ?",
                (reservation, kind, text),
            ).fetchone()
        ):
            return
        self.db.execute(
            "INSERT INTO frame_records(reservation,at,kind,detail) VALUES(?,?,?,?)",
            (reservation, self.clock(), kind, text),
        )

    def _frame_record(self, reservation, status):
        """The additive ``frame_record`` of a status: verdict, last sequence and the digest of
        every row, in order. A terminal verdict appends its ``terminal`` row first, so a verdict
        returned here is always covered by the digest returned with it."""
        verdict = frame_verdict(status.get("status"), status.get("reason"))
        if verdict != "open":
            with self.db:
                self._frame_note(
                    reservation,
                    "terminal",
                    {"status": status.get("status"), "verdict": verdict},
                    once=True,
                )
        rows = self.db.execute(
            "SELECT sequence,kind,at,detail FROM frame_records WHERE reservation=? "
            "ORDER BY sequence",
            (reservation,),
        ).fetchall()
        digest = hashlib.sha256(
            json.dumps([list(row) for row in rows], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return dict(
            reservation=reservation,
            verdict=verdict,
            sequence=rows[-1][0] if rows else 0,
            record_digest=digest,
        )

    def _first_recovery_cause(self, reservation, cause):
        """Inside the caller's transaction, before it sets ``recovery``: keep the frame's first
        stop cause (closed token). Nothing is written for a frame already in recovery or with a
        recorded cause: the first cause wins."""
        if cause not in SERVICE_STOP_CAUSES:
            raise ValueError("stop_cause")
        self.db.execute(
            "UPDATE reservations SET stop_cause=? "
            "WHERE reservation=? AND recovery=0 AND stop_cause IS NULL",
            (cause, reservation),
        )

    def _recorded_stop_cause(self, operation):
        """The guardian's question: why did this service put ``operation`` into stop-only
        recovery? The first recorded cause; ``stop_only_recovery`` for a frame in recovery
        with none recorded (a path that names no cause); None when it is not in recovery."""
        found = self.db.execute(
            "SELECT recovery, stop_cause FROM reservations WHERE operation=?", (operation,)
        ).fetchone()
        if found is None or not found[0]:
            return None
        return found[1] if found[1] in SERVICE_STOP_CAUSES else STOP_ONLY_RECOVERY_CAUSE

    def _cancel(self, operation):
        """``guardian.cancel``, then record that a stop was requested for the frame."""
        self.guardian.cancel(operation)
        row = self.db.execute(
            "SELECT reservation FROM reservations WHERE operation=?", (operation,)
        ).fetchone()
        if row:
            with self.db:
                self._frame_note(row[0], "stop_requested", once=True)

    def _row(self, reservation=None, operation=None):
        self.db.row_factory = __import__("sqlite3").Row
        row = self.db.execute(
            "SELECT * FROM reservations WHERE "
            + ("reservation=?" if reservation else "operation=?"),
            (reservation or operation,),
        ).fetchone()
        if not row:
            raise ValueError("reservation_missing")
        return dict(row)

    def _send(self, row, action, provider_id=None):
        if action in ("read_instance", "read_group"):
            self._read_began = None
            made = getattr(self, "_frame_reads", None)
            read = made.pop(row.get("reservation"), None) if made else None
            if read is not None and action == "read_instance" and read.provider_id == provider_id:
                # This poll's read, already made beside the batch's others: it answers or fails
                # here exactly as it did there, once. A retry of it reads the provider again.
                self._read_began = read.began
                if read.error is not None:
                    raise read.error
                return read.result
        with alarm_budget(6):
            return self._bounded_send(row, action, provider_id)

    # Call-counter purpose of an action that has only one (a stop inside a poll is a stop).
    ACTION_PURPOSES = {
        "gpu_class": "price",
        "list_groups": "list",
        "stop": "stop",
        "delete": "delete",
        "read_events": "events",
        "read_logs": "logs",
    }
    # Purpose of an action when no ``_calling`` block names one.
    DEFAULT_PURPOSES = {"read_absence": "absence", "read_name": "absence"}

    @contextmanager
    def _calling(self, purpose):
        """Label this thread's provider calls with a closed purpose (the call counter only)."""
        local = getattr(self, "_purpose", None)
        if local is None:
            yield
            return
        previous = getattr(local, "name", None)
        local.name = purpose
        try:
            yield
        finally:
            local.name = previous

    def salad_calls(self):
        """The ``salad_calls`` health block: this process's Salad request counts. With the
        custody observation cache on it also has ``custody``: custody calls (not requests) per
        minute answered from the cache, read fresh, and the fresh reads before outputs complete."""
        block = self.call_stats.snapshot(self.clock())
        limiter = getattr(self, "limiter", None)
        if limiter is not None:
            block["limiter"] = limiter.stats()
        if self.custody_observation_max_age_seconds > 0:
            block["custody"] = [
                {"start": start, **counts}
                for start, counts in sorted(self._custody_minutes.items())
            ]
        return block

    # Limiter class of a call-counter purpose (salad_limiter.py). Unknown purposes are P3.
    LIMIT_CLASSES = {
        "stop": "P0",
        "poll_stopping": "P0",
        "bind": "P1",
        "custody_fresh": "P1",
        "close_check": "P1",
        "probe": "P1",
        "price": "P1",
        "events": "P1",
        "poll": "P2",
    }

    def _limit_class(self, purpose):
        local = getattr(self, "_purpose", None)
        if local is not None and getattr(local, "promoted", False) and purpose == "poll":
            return "P1"
        return self.LIMIT_CLASSES.get(purpose, "P3")

    def _limit_wait(self, cls):
        """A binding (P1) request outside a pass waits up to LIMITER_P1_WAIT_SECONDS for a
        slot, then fails as a transient read. Inside a pass nothing waits or is refused here
        (a P1 request is sent and counted; a poll was decided before its tick)."""
        limiter = getattr(self, "limiter", None)
        if limiter is None or cls != "P1" or self.retry_windows is not None:
            return
        if limiter.admit("P1"):
            return
        # One wait per refusal: the read's own retries right after a refusal do not wait
        # again, so one call is delayed at most LIMITER_P1_WAIT_SECONDS in total.
        local = getattr(self, "_purpose", None)
        start = self.limiter_monotonic()
        refused = None if local is None else getattr(local, "p1_refused_at", None)
        if refused is None or not 0 <= start - refused < 2 * LIMITER_P1_WAIT_SECONDS:
            while self.limiter_monotonic() < start + LIMITER_P1_WAIT_SECONDS:
                self.limiter_sleep(0.05)
                if limiter.admit("P1"):
                    return
        if local is not None:
            local.p1_refused_at = self.limiter_monotonic()
        limiter.note_deferred("P1")
        raise ProviderUnknown("provider_unavailable", RATE_DEFERRED)

    def _note_custody(self, which):
        """Count one custody call (``cached``, ``fresh`` or ``fresh_final``); last 6 minutes."""
        if self.custody_observation_max_age_seconds <= 0:
            return
        start = int(self.clock() // 60) * 60
        for old in [m for m in self._custody_minutes if m < start - 300]:
            del self._custody_minutes[old]
        counts = self._custody_minutes.setdefault(
            start, {"cached": 0, "fresh": 0, "fresh_final": 0}
        )
        counts[which] += 1

    def _call_observer(self, action):
        stats, clock = self.call_stats, self.clock
        local = getattr(self, "_purpose", None)
        named = None if local is None else getattr(local, "name", None)
        purpose = self.ACTION_PURPOSES.get(action) or named
        purpose = purpose or self.DEFAULT_PURPOSES.get(action, "other")
        limiter = getattr(self, "limiter", None)
        cls = self._limit_class(purpose)

        def observe(kind, outcome, seconds, flags):
            stats.note(kind, purpose, outcome, seconds, flags, clock())
            if limiter is not None and outcome != "local":
                # Counted as it is reported (the transport reports each attempted request).
                limiter.note_send(cls)
                if stale_resend(outcome, flags):
                    # One report, two wire requests: the stale first attempt counts too
                    # (in the window only; the breaker sees the final outcome).
                    limiter.note_send(cls)
                retry_after = flags.get("retry_after") if isinstance(flags, dict) else None
                limiter.note_result(outcome, retry_after)

        return observe

    # Explicit admission reserve for stop/reconciliation after the run deadline.
    # This is not automatic renewal or proof the provider can always terminate.
    STOP_RECOVERY_MARGIN_SECONDS = 60

    def _credential(self):
        metadata = self.resolver.metadata(self.reference)
        now = self.clock()
        if (
            metadata.version != self.version
            or metadata.revoked
            or metadata.purpose != "salad_management"
            or not 0 <= now - metadata.checked_at <= 5
            or metadata.expires_at <= now + 2
        ):
            raise ValueError("credential_unavailable")
        return metadata

    def _require_stop_coverage(self, deadline):
        metadata = self._credential()
        if metadata.expires_at <= deadline + self.STOP_RECOVERY_MARGIN_SECONDS:
            raise ValueError("stop_credential_window_insufficient")

    def _bounded_send(self, row, action, provider_id):
        if action == "stop":
            self._stops_sent = getattr(self, "_stops_sent", 0) + 1
        proposal = RemoteProposal.model_validate_json(row["proposal"])
        self._credential()
        local = getattr(self, "_purpose", None)
        named = None if local is None else getattr(local, "name", None)
        purpose = self.ACTION_PURPOSES.get(action) or named
        self._limit_wait(self._limit_class(purpose or self.DEFAULT_PURPOSES.get(action, "other")))
        with self.resolver.resolve(self.reference, self.version) as secret:
            transport = self.transport_factory(proposal.selection)
            stats = getattr(self, "call_stats", None)
            if stats is not None and callable(getattr(transport, "attach", None)):
                transport.attach(
                    observer=self._call_observer(action),
                    session=getattr(self, "provider_session", None),
                )
            if action == "gpu_class":
                result = transport.gpu_class(proposal.selection, secret)
            elif action == "read_absence":
                result = transport.read_absence(proposal.selection, secret)
            elif action == "list_groups":
                result = transport.list_groups(proposal.selection, secret)
            elif action == "read_name":
                result = transport.read_name(proposal.selection, secret)
            else:
                result = transport.send(action, proposal.selection, provider_id, secret)
        if result.status not in {"observed", "pending"}:
            raise ProviderUnknown(
                getattr(result, "reason", None),
                getattr(result, "detail", None),
                getattr(result, "field", None),
                getattr(result, "request_kind", None),
                getattr(result, "address_family", None),
                getattr(result, "http_status", None),
                getattr(result, "retry_after_seconds", None),
            )
        return result

    def _record_read_failure(self, row, kind, code, error=None):
        """Deduplicated (per code per minute) closed reason a provider read gave up with."""
        try:
            # Only bound runs: on a never-bound reservation a failed read is the expected
            # lost-create probe, not a run diagnostic.
            if not row.get("reservation") or not row.get("provider_id"):
                return
            now = self.clock()
            last = self.db.execute(
                "SELECT at FROM events WHERE reservation=? AND kind=? AND detail=? "
                "ORDER BY sequence DESC LIMIT 1",
                (row["reservation"], kind, code),
            ).fetchone()
            reason, detail, field, request_kind = read_failure_diagnostics(error)
            tokens = dict(reason=reason, detail=detail, field=field, request_kind=request_kind)
            family = getattr(error, "address_family", None)
            if family in ("ipv4", "ipv6"):
                tokens["address_family"] = family  # ADR 0229: the family that connected
            companion = None if reason is None else json.dumps(tokens, sort_keys=True)
            if (
                last
                and 0 <= now - last[0] < WORKLOAD_REFUSAL_DEDUP_SECONDS
                and self._last_event_detail(row["reservation"], kind + READ_FAILURE_REASON_SUFFIX)
                == companion
            ):
                return
            with self.db:
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (row["reservation"], row.get("operation"), now, kind, code),
                )
                if companion is not None:
                    # The transport's closed diagnostics for the same failure; the outward
                    # code above stays provider_unknown.
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,?,?)",
                        (
                            row["reservation"],
                            row.get("operation"),
                            now,
                            kind + READ_FAILURE_REASON_SUFFIX,
                            companion,
                        ),
                    )
        except Exception:
            self.diagnostic_write_failures += 1

    def _last_event_at(self, reservation, kind):
        """Time of the latest recorded event of ``kind``: for a deduplicated diagnostic it
        is the first occurrence within its minute, not the latest occurrence."""
        last = self.db.execute(
            "SELECT at FROM events WHERE reservation=? AND kind=? ORDER BY sequence DESC LIMIT 1",
            (reservation, kind),
        ).fetchone()
        return last[0] if last else None

    def _read_failure_diagnostics(self, reservation, kind):
        """Closed transport diagnostics of the latest ``kind`` failure (None when unknown)."""
        raw = self._last_event_detail(reservation, kind + READ_FAILURE_REASON_SUFFIX)
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {}
        if type(parsed) is not dict:
            parsed = {}
        prefix = "last_" + kind.replace("_failed", "_failure")
        return {
            f"{prefix}_{name}": parsed.get(name)
            for name in ("reason", "detail", "field", "request_kind")
        }

    def _last_event_detail(self, reservation, kind):
        last = self.db.execute(
            "SELECT detail FROM events WHERE reservation=? AND kind=? "
            "ORDER BY sequence DESC LIMIT 1",
            (reservation, kind),
        ).fetchone()
        return last[0] if last else None

    @staticmethod
    def _jittered_sleep(backoff):
        """Sleep 50-100% of ``backoff`` so concurrent readers do not retry in lockstep."""
        time.sleep(backoff * (0.5 + 0.5 * random.random()))

    def _retrying_read(self, row, column, read, *, give_up=None, failure_kind, health=True):
        """Run ``read`` with a bounded retry of fast transient provider failures.

        Only provider_unknown (a failed or non-observed provider reply) and timeouts are
        retried, at most len(PROVIDER_READ_BACKOFF_SECONDS) times, after a short backoff
        and only while PROVIDER_READ_BUDGET_SECONDS (from the first read of this kind in
        the loop pass, or from this call outside the loop) leaves room for another full
        read. Anything else, and the
        last failure, propagates (as ``give_up`` when given): fail-closed exactly as
        before. Retries are added to the reservation's cumulative ``column`` when a
        reservation exists, whether or not a later attempt succeeds.

        ``health=False`` (ADR 0309) is for a read whose failure is an expected answer, the
        reserved-name read of an unbound recovering frame: it is tried once per call and
        moves neither side of the ADR 0298 service-level read record.
        """
        assert failure_kind in PROVIDER_READ_WINDOW_KIND_NAMES
        attempts = PROVIDER_READ_ATTEMPTS if health else 1
        # A health=False read still starts the pass's shared retry window via setdefault below;
        # that is harmless and not a health effect.
        started = (
            self.retry_windows.setdefault(failure_kind, self.retry_monotonic())
            if self.retry_windows is not None
            else self.retry_monotonic()
        )
        retries = 0
        try:
            for attempt in range(attempts):
                try:
                    value = read()
                except (ValueError, TimeoutError) as error:
                    # Nothing was sent, so it says nothing about the provider's reads, and the
                    # wait for a slot was already spent: a transient failure, not tried again.
                    deferred = getattr(error, "detail", None) == RATE_DEFERRED
                    if health and not deferred:
                        self._note_provider_read(False)
                    transient = (
                        isinstance(error, TimeoutError) or str(error) == "provider_unknown"
                    ) and not is_deterministic_read_failure(error)
                    backoff = (
                        PROVIDER_READ_BACKOFF_SECONDS[attempt]
                        if attempt < len(PROVIDER_READ_BACKOFF_SECONDS)
                        else None
                    )
                    elapsed = self.retry_monotonic() - started
                    if (
                        not transient
                        or deferred
                        or backoff is None
                        or attempt + 1 >= attempts
                        or PROVIDER_READ_BUDGET_SECONDS - elapsed < backoff + PROVIDER_READ_SECONDS
                    ):
                        self._record_read_failure(
                            row,
                            failure_kind,
                            "timeout" if isinstance(error, TimeoutError) else refusal_code(error),
                            error,
                        )
                        if give_up is not None:
                            # Callers that tolerate a brief outage (ADR 0204) need to know
                            # whether the last failure was transient; never its text.
                            give_up.transient_read = transient
                            raise give_up from None
                        raise
                    retries += 1
                    self.retry_sleep(backoff)
                    continue
                if health:
                    self._note_provider_read(True)
                return value
            raise give_up or ValueError("provider_unknown")
        finally:
            if retries and row.get("reservation"):
                with self.db:
                    self.db.execute(
                        f"UPDATE reservations SET {column}={column}+? WHERE reservation=?",
                        (retries, row["reservation"]),
                    )

    def _note_provider_read(self, succeeded):
        """ADR 0298: move the service-level read record (exact success, or one failed read)."""
        now = self.clock()
        if succeeded:
            self.provider_read_last_success = now
            self.provider_read_consecutive_failures = 0
            return
        self.provider_read_consecutive_failures += 1
        window = now - PROVIDER_READ_HEALTH_WINDOW_SECONDS
        self.provider_read_failure_times = [
            at for at in self.provider_read_failure_times if at > window
        ] + [now]

    def set_first_call_deadline(self, seconds):
        """ADR 0305: apply a reloaded first-call deadline (validated by the shared validator).
        Frames already assigned count from now (``SaladGuardian.set_first_call_seconds``).
        Returns whether the value changed."""
        validate_service_parameters(first_call_deadline_seconds=seconds)
        changed = self.guardian.set_first_call_seconds(seconds, self.clock())
        self.first_call_deadline_seconds = seconds
        return changed

    def provider_reads(self):
        """ADR 0298: the additive ``provider_reads`` block of the read-only capacity answer.

        Wall-clock seconds; ``last_success_at`` is None until this process has made one exact
        read. Failures older than PROVIDER_READ_HEALTH_WINDOW_SECONDS are not counted."""
        now = self.clock()
        window = now - PROVIDER_READ_HEALTH_WINDOW_SECONDS
        return dict(
            last_success_at=self.provider_read_last_success,
            consecutive_failures=self.provider_read_consecutive_failures,
            failures_in_window=sum(1 for at in self.provider_read_failure_times if at > window),
            window_seconds=PROVIDER_READ_HEALTH_WINDOW_SECONDS,
            now=now,
        )

    def _rate(self, row):
        """Fresh published rate; a fast transient read failure is retried (bounded).

        Every attempt must yield an exact, fresh (<= 5 s) observation; a stale or
        mismatched observation, a credential refusal or any other error is never
        retried, and when all attempts fail the rate is unknown and the caller fences
        and stops. Retries count in rate_read_retries.

        A shared price (same ``_price_key``) observed at most PRICE_SHARE_SECONDS ago is
        returned without a read, after the same local credential check a read makes.
        """
        refused = self._refresh_refusals.pop(row.get("reservation"), None)
        if refused is not None and 0 <= self.clock() - refused[0] <= PRICE_SHARE_SECONDS:
            # This frame's own read already failed (with its retries) in this pass's refresh,
            # recorded there: it fails here exactly as that read did, never retried twice.
            error = ValueError("rate_unknown")
            error.transient_read = refused[1]
            raise error
        key = self._price_key(row)
        shared = self._shared_prices.get(key) if key is not None else None
        if shared is not None and 0 <= self.clock() - shared[1] <= PRICE_SHARE_SECONDS:
            try:
                self._credential()
            except ValueError:
                pass  # read as before, which refuses the same way
            else:
                return shared
        return self._read_rate(row, key)

    def _read_rate(self, row, key):
        """The bounded rate read; a success is stored as the shared price under ``key``."""
        price, at = self._retrying_read(
            row,
            "rate_read_retries",
            lambda: self._rate_once(row),
            give_up=ValueError("rate_unknown"),
            failure_kind=RATE_READ_KIND,
        )
        if key is not None:
            shared = self._shared_prices.get(key)
            if shared is None or not at < shared[1]:
                self._shared_prices[key] = (price, at)
        return price, at

    @staticmethod
    def _price_key(row):
        """Shared-price key: organization, GPU class, priority and the resources the read checks
        against the class bounds. None (never shared) for a CPU-only or unreadable proposal."""
        try:
            selection = RemoteProposal.model_validate_json(row["proposal"]).selection
            r, salad = selection.resources, selection.salad
            if r.gpu_count == 0 or salad is None:
                return None
            return (
                salad.organization,
                normalized_uuid(r.gpu_class),
                salad.priority or "high",
                r.gpu_count,
                r.cpu_millicores,
                r.memory_mb,
                r.disk_mb,
            )
        except Exception:
            return None

    def _refresh_shared_prices(self):
        """Once per loop pass: read each GPU class in use whose shared price is older than
        PRICE_REFRESH_SECONDS, once, with the pass's rate retry window. Only frames that the
        loop would still re-price count (not closed, settled or already stopping). A failure
        stores nothing: the frame whose read it was fails its next price read as this read did
        (``_refresh_refusals``: tolerated or fenced as before, never retried twice), and every
        other frame reads for itself."""
        done = set()
        for (name,) in self.db.execute("SELECT reservation FROM reservations").fetchall():
            if name in self._closed_frames or name in self._pass_idle:
                continue
            try:
                row = self._row(name)
                key = self._price_key(row)
                if key is None or key in done:
                    continue
                if self._settled(row) or self._already_stopping(row):
                    continue
                done.add(key)
                shared = self._shared_prices.get(key)
                if shared is not None and 0 <= self.clock() - shared[1] <= PRICE_REFRESH_SECONDS:
                    continue
            except Exception:
                continue
            try:
                self._read_rate(row, key)
            except Exception as error:
                # That frame's next price read fails as this read did (tolerated or fenced by
                # today's rules); other frames of the class read for themselves.
                if not is_db_busy(error):
                    self._refresh_refusals[name] = (
                        self.clock(),
                        bool(getattr(error, "transient_read", False)),
                    )

    def _rate_once(self, row):
        result = self._send(row, "gpu_class")
        o = result.observation
        p = RemoteProposal.model_validate_json(row["proposal"])
        cpu_only = p.selection.resources.gpu_count == 0
        if (
            result.status != "observed"
            or type(o) is not dict
            or o.get("selection_digest") != canonical_digest(p.selection.model_dump(mode="json"))
            or (
                # A CPU-only route has no GPU class: its rate is the operator's reviewed CPU
                # rate (ADR 0062), never a published GPU price.
                o.get("gpu_class_id") is not None
                or o.get("price_basis") != "operator_cpu_rate_not_actual_cost"
                if cpu_only
                else (
                    normalized_uuid(o.get("gpu_class_id"))
                    != normalized_uuid(p.selection.resources.gpu_class)
                    or o.get("price_basis") != "published_gpu_hourly_rate_not_actual_cost"
                )
            )
            or type(o.get("hourly_price_usd")) is not str
        ):
            raise ValueError("rate_observation_invalid")
        at = _parse_utc(o["observed_at"]).timestamp()
        price = Decimal(o["hourly_price_usd"])
        if not price.is_finite() or price <= 0:
            raise ValueError("rate_observation_invalid")
        if not 0 <= self.clock() - at <= 5:
            raise ValueError("rate_stale")
        return price, at

    def _account(self, row, *, force=False):
        now, last = self.clock(), row["accounted_at"]
        if last is None:
            return
        try:
            stopped = self._lost_create_closed(row) or (
                row["provider_id"]
                and self.guardian.status(row["operation"])["status"] in {"stopped", "reconciled"}
            )
        except ValueError:
            stopped = False
        estimate = Decimal(row["accrued_cents"])
        # Salad bills only while an instance runs: nothing accrues before the
        # instance is first observed running (allocation/image pull are free).
        started = row["first_running_at"]
        if (not stopped or force) and row["rate"] and started is not None:
            elapsed = max(0, now - max(last, started))
            estimate += Decimal(row["rate"]) * Decimal(str(elapsed)) * 100 / 3600
        escalation = row["cost_cap"] is not None and estimate > row["cost_cap"]
        if stopped and row["provider_id"] and not force and escalation <= bool(row["escalation"]):
            # A bound frame the guardian stopped or reconciled (final: never re-armed, never
            # force-frozen again) accrues nothing more and keeps its escalation: nothing changes,
            # so nothing is written. Its frozen estimate still counts in the total.
            return
        with self.db:
            self.db.execute(
                "UPDATE reservations SET accrued_cents=?,accounted_at=?,"
                "escalation=MAX(escalation,?) WHERE reservation=?",
                (format(estimate, "f"), max(now, last), int(escalation), row["reservation"]),
            )

    @staticmethod
    def _cap_start(row):
        """When the running cap starts: the instance's own first ``running`` (or the workload's
        begin), never an accrual-only group ``running`` read over a pulling instance."""
        if row["seen_running_at"] is not None:
            return row["seen_running_at"]
        return None if row["accrual_only"] else row["first_running_at"]

    def _stop_deadline(self, row):
        """Earliest billed-time bound: route (provisioning) deadline, or the
        first-running instant plus the approved running window once running."""
        # Accrual is backdated (first_running_at) for cost; the stop deadline runs
        # from the actual first sighting so a backdate never cuts a run short.
        started = self._cap_start(row)
        if row["running_seconds"] is None or started is None:
            return row["deadline"]
        return min(row["deadline"], started + row["running_seconds"])

    def _billed_remaining(self, row):
        """Worst-case remaining billed seconds from now: an upper bound, never an understatement.

        Once the running cap has started, the stop deadline bounds it. Before accrual starts
        (no ``running`` read yet), billing can last at most the running window. A frame that
        is already accruing over a pulling instance (an accrual-only group ``running`` read)
        has no running cap yet: the pull can last until the route deadline and the cap then
        stops it no later than that deadline, so its bound is the whole route deadline."""
        now = self.clock()
        if row["running_seconds"] is None or self._cap_start(row) is not None:
            return self._stop_deadline(row) - now
        if row["first_running_at"] is not None:
            return row["deadline"] - now
        return min(row["deadline"] - now, row["running_seconds"])

    @staticmethod
    def _lost_create_closed(row):
        """A never-bound reservation resolved lost-create absent (and still unbound)."""
        return bool(row["lost_create_resolution"]) and not row["provider_id"]

    def _settled(self, row):
        if self._lost_create_closed(row):
            return True
        try:
            return bool(row["provider_id"]) and self.guardian.status(row["operation"])[
                "status"
            ] in {"stopped", "reconciled"}
        except ValueError:
            return False

    @staticmethod
    def _hold_floor(record):
        """ADR 0238: True for a lost-create resolution that must never settle below its hold
        (an operator's partial-list attestation after a ``ready``). An unreadable marker holds."""
        return "zero_cost_refused" in record or "settle_floor" in record

    def _late_watch_held(self, row):
        """True while a lost-create-closed frame still holds its per-run cap in the total
        (``_late_watch_held_until``)."""
        until = self._late_watch_held_until(row)
        return until is not None and self.clock() < until

    def _late_watch_held_until(self, row):
        """Until when a lost-create-closed frame holds its per-run cap in the total: ``None``
        when it never does, ``math.inf`` when it always does, else the watch's end.

        The 24 h late-resource watch can reopen such a frame (a late group under its reserved
        name), which then counts ``max(accrued, hold)`` again. Keeping that hold committed for
        the whole watch means a reopening can never push the total past the cap. A frame
        proven absent after Salad's own clean create rejection (``create_rejected``) is a
        rejected-absent frame, not a lost create: it frees its hold at once (ADR 0041 7.2).
        So does a ``never_ready`` frame: it never answered "ready", so no create was sent.
        An ``automatic`` resolution keeps the hold, since a create may have been sent.
        An unreadable resolution record holds (fails closed)."""
        if not self._lost_create_closed(row):
            return None
        try:
            record = json.loads(row["lost_create_resolution"])
            if record["kind"] in {"create_rejected", "never_ready"}:
                return None
            if self._hold_floor(record):
                # ADR 0238 (sent-create rule): a partial-list attestation after a ``ready``
                # never proves the create did not bill. The hold is its settled bound and stays
                # committed past the watch.
                return math.inf
            until = float(record["resolved_at"]) + LOST_CREATE_WATCH_SECONDS
            if math.isnan(until):
                return math.inf
            return until
        except Exception:
            return math.inf

    def _committed(self, *, exclude=None, account=True):
        """Estimated spend plus still-possible per-run exposure over all reservations.

        A stopped/reconciled reservation contributes only its frozen accrued
        estimate; any other contributes the larger of its accrual and its
        admitted per-run cap. A lost-create-closed frame still under the late-resource
        watch counts as the latter (``_late_watch_held``).

        ADR 0238: a bound frame once seen final (guardian ``stopped`` or ``reconciled``; final
        states are never re-armed, and its accounting writes nothing more) is summed from its
        stored accrual without accounting it or reading its guardian status again, so the cost
        of a status or a reserve grows with the open frames, not with every frame ever seen."""
        total = Decimal(0)
        for name, accrued_text, provider_id, resolution in self.db.execute(
            "SELECT reservation,accrued_cents,provider_id,lost_create_resolution FROM reservations"
        ).fetchall():
            if name == exclude:
                continue
            if name in self._final_bound:
                total += Decimal(accrued_text)
                continue
            cached = self._final_never_bound.get(name)
            if cached is not None:
                judged, hold, until = cached
                if not provider_id and resolution and judged == resolution and self.clock() < until:
                    # A never-bound frame accrues nothing: its stored accrual (this query's own
                    # column), or ``max(accrued, hold)`` while the watch holds its cap. No row
                    # read, no accounting, no write while the same resolution stands.
                    accrued = Decimal(accrued_text)
                    total += accrued if hold is None else max(accrued, hold)
                    continue
                del self._final_never_bound[name]
            row = self._row(name)
            never_bound = self._lost_create_closed(row)
            if account and not never_bound:  # never inside a caller's write transaction
                # A lost-create-closed frame is skipped: it never ran (``first_running_at`` is
                # NULL), so accounting would only rewrite ``accounted_at``.
                self._account(row)
                row = self._row(name)
            accrued = Decimal(row["accrued_cents"])
            if never_bound:
                until = self._late_watch_held_until(row)
                hold = None
                if until is not None and self.clock() < until:
                    hold = Decimal(self._reserved_cap(row))
                else:
                    until = math.inf  # the hold has ended (or never applied): accrual for good
                total += accrued if hold is None else max(accrued, hold)
                self._final_never_bound[name] = (row["lost_create_resolution"], hold, until)
                continue
            if self._settled(row):
                total += accrued
                if row["provider_id"]:
                    # Final (stopped/reconciled) bound frame: from now on its stored accrual.
                    self._final_bound.add(name)
                continue
            total += max(accrued, Decimal(self._reserved_cap(row)))
        return total

    @staticmethod
    def _reserved_cap(row):
        """The frame's per-run cap: the recorded one, else the approved cap from the retained
        proposal (never ~0 for a reserved-but-unbilled run)."""
        cap = row["cost_cap"]
        if cap is None:
            proposal = RemoteProposal.model_validate_json(row["proposal"])
            cap = proposal.selection.salad.execution.max_cost_cents
        return cap

    def _already_stopping(self, row):
        """True when the frame is already stopping: stop-only recovery is set, or its guardian
        assignment has left ``armed`` (a stop decision, a cancel, or retained output)."""
        if row["recovery"]:
            return True
        if not row["provider_id"]:
            return False
        try:
            state = self.guardian.status(row["operation"])
        except ValueError:
            return False  # no assignment yet: nothing is stopping it
        return state["status"] != "armed" or state["reason"] != "armed"

    def _stale_rate_tolerated(self, row, error):
        """ADR 0204: a transient rate-read failure on a bound frame whose last good rate
        observation is within RATE_STALE_WINDOW_SECONDS keeps the last known rate.

        ADR 0332: this holds before first running too (a group ``deploying`` its image pull),
        under exactly the same bound. Money-safety invariant: a tolerated read never extends
        the window (``rate_at`` stays the last GOOD observation, so at most
        RATE_STALE_WINDOW_SECONDS pass on a stale rate, running or not); a frame with no
        recorded group (``provider_id``), no good rate ever observed, a rate already marked
        unknown, or a budget fence fails closed at once; the per-run cap check still runs at
        the last known rate; and a deterministic failure still fences. Salad bills nothing
        before an instance runs, so the pre-running case is the cheaper one."""
        if not getattr(error, "transient_read", False):
            return False
        if not row["provider_id"]:
            return False  # not bound: no group to keep, fail closed as before
        if row["rate"] is None or row["rate_at"] is None or row["rate_unknown"]:
            return False
        if row["budget_fenced"]:
            return False
        return 0 <= self.clock() - row["rate_at"] < RATE_STALE_WINDOW_SECONDS

    def _budget(self, row, *, refresh, tolerate=False, fence_transient=True):
        """Account, then (``refresh``) re-read the published rate and fence on a stale,
        unknown or changed rate or on planned exposure past the per-run cap.

        ``tolerate`` (the guardian loop and the driver heartbeat on a bound frame, ADR 0204):
        a frame that is already stopping is neither refreshed nor fenced (accrual at the last
        rate continues), and a transient rate-read failure on a running frame keeps the last
        known rate within RATE_STALE_WINDOW_SECONDS of its observation (running or, ADR 0332,
        not yet running).

        ``fence_transient=False`` (an admission before anything can bill: ``bind``, ``ready``,
        a heartbeat on an unbound frame): a transient rate-read failure refuses the call as
        RATE_UNREADABLE and leaves the frame as it was, so the caller may ask again; nothing is
        admitted on an unread rate. Every other failure, a changed rate and a cap breach fence."""
        self._account(row)
        row = self._row(row["reservation"])
        if tolerate and self._already_stopping(row):
            return
        stale = False
        try:
            price, at = (
                self._rate(row)
                if refresh
                else (Decimal(row["rate"]) if row["rate"] else None, row["rate_at"])
            )
        except TimeoutError:
            # The enclosing request's own alarm: a failed read is always a ValueError here, so
            # this says nothing about the rate.
            raise
        except Exception as error:
            if not (tolerate and self._stale_rate_tolerated(row, error)):
                if not fence_transient and getattr(error, "transient_read", False) is True:
                    raise ValueError(RATE_UNREADABLE) from None
                self._exposure_fence(row)
                raise ValueError("rate_unknown") from None
            price, at, stale = Decimal(row["rate"]), row["rate_at"], True
        changed = row["rate"] is not None and price is not None and price != Decimal(row["rate"])
        if changed:
            price = max(price, Decimal(row["rate"]))
        fresh = (
            price is not None
            and at is not None
            and 0 <= self.clock() - at <= (RATE_STALE_WINDOW_SECONDS if stale else 5)
        )
        required = (
            Decimal(row["accrued_cents"])
            + (price or Decimal(0)) * Decimal(str(max(0, self._billed_remaining(row)))) * 100 / 3600
        )
        fenced = changed or not fresh or row["budget_fenced"] or required > row["cost_cap"]
        with self.db:
            self.db.execute(
                "UPDATE reservations SET rate=?,rate_at=?,rate_unknown=?,"
                "budget_fenced=MAX(budget_fenced,?) WHERE reservation=?",
                (
                    format(price, "f") if price else None,
                    at,
                    int(not fresh or changed),
                    int(fenced),
                    row["reservation"],
                ),
            )
        if fenced:
            self._exposure_fence(
                row, cause="cost_cap" if required > row["cost_cap"] else "rate_unknown"
            )
            raise ValueError("exposure_fenced")

    def _require_fresh_loop(self, accepted):
        """Refuse unless the loop pass was fresh when the request was accepted; returns now."""
        finished = self.clock()
        if (
            self.loop_at is None
            or type(accepted) not in {int, float}
            or not math.isfinite(accepted)
            or accepted > finished
            or not 0 <= accepted - self.loop_at <= ADMIN_LOOP_FRESH_SECONDS
        ):
            raise ValueError("guardian_loop_unready")
        return finished

    def _require_fresh_verifier(self):
        if self.jwt.refreshed is None or not 0 <= self.clock() - self.jwt.refreshed <= 3600:
            raise ValueError("workload_verifier_unready")

    def _open_billable_frames(self, operation, *, account=True):
        """Frames other than ``operation`` that may still bill: not yet ``stopped`` or
        ``reconciled`` (proven-absent frames reconcile). An ambiguous create with no provider
        id still counts until it is resolved (ADR 0041 section 7.2, resolved question 4a)."""
        return len(self._open_frames(operation, account=account))

    def _open_frames(self, operation, *, account=True):
        """The rows counted by ``_open_billable_frames``.

        Only each frame's verdict is needed, so this takes ``_frame_verdict`` (the same branch
        ``_status`` uses) instead of building the whole status per frame: the status also sums
        the total committed spend over every reservation, which made one reserve quadratic in
        the reservation count. With ``account`` each frame is accounted once, as ``_status``
        did; without it nothing is written, so it may run inside the reserve transaction."""
        others = self.db.execute(
            "SELECT reservation FROM reservations WHERE operation!=?", (operation,)
        ).fetchall()
        rows = []
        for (other,) in others:
            if account:
                self._account(self._row(other))
            row = self._row(other)
            if self._counts_open(row):
                rows.append(row)
        return rows

    def _counts_open(self, row):
        """True when ``row`` counts against ``max_open_billable_frames``."""
        return self._frame_verdict(row) not in {"stopped", "reconciled"} or bool(
            # ADR 0228: a watch that could not read for its whole clock counts again.
            self._lost_create_closed(row) and row["watch_needs_operator"]
        )

    @staticmethod
    def _same_provider_group(row, profile):
        """True when ``row``'s approved selection names the same Salad group as ``profile``. Two
        open frames under one reserved name would read, bind and stop the same provider group."""
        other = RemoteProposal.model_validate_json(row["proposal"]).selection.salad
        return (other.organization, other.project, other.group) == (
            profile.organization,
            profile.project,
            profile.group,
        )

    def _enforce_total_cap(self):
        """Aggregate backstop for the total cap, once per loop pass.

        Admission keeps the sum of every frame's hold within the cap, and each frame is stopped
        before its own accrual passes its hold, so this fires only on an overshoot (a frame's
        accrual past its hold, or a cap lowered across a restart). Then every frame that may
        still bill is fenced and stopped, not only the one that overshot: no frame's accrual
        can ever be offset against another frame's hold.

        An unreadable total still fails closed (every frame that may bill is fenced), but under
        its own cause ``accounting_unavailable`` (event ``accounting_unavailable``): the cap was
        not shown to be breached, the service could not read its own accounting, so control may
        retry the stage within ``retry.infra_retries``. Only a total read and found over the cap
        is ``total_cap`` (never retried)."""
        try:
            # Outside any transaction, so every frame is accounted up to now first.
            breached = self._committed() > self.total_cap_cents
            cause, kind, detail = "total_cap", "total_cap_breached", str(self.total_cap_cents)
        except Exception as error:
            breached = True
            cause, kind = ACCOUNTING_UNAVAILABLE_CAUSE, ACCOUNTING_UNAVAILABLE_CAUSE
            detail = type(error).__name__  # the exception type name only, never its text
        if not breached:
            return
        for (name,) in self.db.execute("SELECT reservation FROM reservations").fetchall():
            try:
                row = self._row(name)
                if self._settled(row) or (row["budget_fenced"] and row["recovery"]):
                    continue
                with self.db:
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,?,?)",
                        (name, row["operation"], self.clock(), kind, detail),
                    )
                    self._frame_note(name, kind, once=True)
                self._exposure_fence(row, cause=cause)
            except Exception:
                # Never let one frame's failure skip the others; the next pass retries.
                self.diagnostic_write_failures += 1

    def _blocking_frames(self, operation, rows=None):
        """The open frames that make ``operation``'s reserve a refusal, at most
        FENCE_BLOCKERS_MAX: reservation (``frame``), owning operation (``attempt``), verdict
        (``status``) and a closed ``reason`` token. Names only: no proposal, route, tenant or
        provider value. ``rows`` are the rows the refusal counted (``_open_frames``, so the
        names agree with the count, ADR 0228 watch frames included); None reads them again
        without accounting writes."""
        if rows is None:
            rows = self._open_frames(operation, account=False)
        blockers = []
        for row in rows[:FENCE_BLOCKERS_MAX]:
            status, reason = self._blocker_state(row)
            blockers.append(
                dict(
                    frame=row["reservation"], attempt=row["operation"], status=status, reason=reason
                )
            )
        return blockers

    def _blocker_state(self, row):
        """(verdict, closed reason token) of one counted open frame, from its own row (and the
        guardian's status for a bound frame). Never raises: an unreadable state is named so."""
        try:
            branch = self._frame_branch(row)
            if branch == "lost_create_closed":
                # Only counted while its late-group watch could not read (ADR 0228).
                return "reconciled", "watch_needs_operator"
            if branch == BIND_PENDING:
                return "reserved", BIND_PENDING
            if branch == "bound":
                state = self.guardian.status(row["operation"])
                reason = state.get("reason")
                return state["status"], (
                    reason
                    if type(reason) is str and re.fullmatch(r"[a-z_][a-z0-9_:]{0,63}", reason)
                    else "bound"
                )
            if not row["recovery"]:
                return "reserved", "live" if row["last_ready_at"] is None else "create_admitted"
            if row["absence_needs_operator"]:
                return "reserved", "absence_needs_operator"
            if row["create_rejection"] and not row["create_rejection_voided"]:
                source = json.loads(row["create_rejection"]).get("source")
                if source == UNCLAIMED_SOURCE:
                    return "reserved", (
                        "unclaimed_release_pending"
                        if row["last_ready_at"] is None
                        else "unclaimed_waiting_margin"
                    )
                return "reserved", "create_rejection_pending"
            if (
                self._never_bound(row)
                and row["last_ready_at"] is None
                and not row["create_rejection_voided"]
            ):
                return "reserved", "never_ready_pending"
            return "reserved", "lost_create_waiting_margin"
        except Exception:
            return "unknown", "state_unreadable"

    def _record_fence_refusal(self, reservation, operation, open_frames, blockers=None):
        """Durable record of a refused reserve: the count, the limit and the blocking frames
        (``_blocking_frames``), so a refusal is diagnosable without a session."""
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO fence_refusals(reservation,operation,at,open_frames,frame_limit,"
                    "blockers) VALUES(?,?,?,?,?,?)",
                    (
                        reservation,
                        operation,
                        self.clock(),
                        open_frames,
                        self.max_open_billable_frames,
                        None if blockers is None else json.dumps(blockers, sort_keys=True),
                    ),
                )
        except Exception:
            self.diagnostic_write_failures += 1

    def _exposure_fence(self, row, cause="rate_unknown"):
        with self.db:
            self._first_recovery_cause(row["reservation"], cause)
            self.db.execute(
                "UPDATE reservations SET recovery=1,budget_fenced=1,rate_unknown=1 "
                "WHERE reservation=?",
                (row["reservation"],),
            )
        try:
            self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        finally:
            if row["provider_id"]:
                try:
                    self._cancel(row["operation"])
                except ValueError:
                    pass

    def _frame_branch(self, row):
        """Which source gives this frame's status: ``bound`` (the guardian), ``bind_pending``,
        ``lost_create_closed`` (proven absent) or ``reserved``. The one place ``_status``,
        ``_frame_verdict`` and ``_blocker_state`` decide it, so they cannot drift.

        ADR 0333: ``bind_pending`` is a frame whose group the guardian's own provider read has
        recorded (``provider_id``) but whose assignment is not armed yet: a ``bind`` between
        that write and ``guardian.arm`` (or one that failed in between). It reads ``reserved``
        (never armed, never final), still counts as an open billable frame, and keeps every
        stop path: the next loop pass arms it (stop-only under recovery) and a retried ``bind``
        arms it after re-reading the same group."""
        if row["provider_id"]:
            return "bound" if self.guardian.assigned(row["operation"]) else BIND_PENDING
        if self._lost_create_closed(row):
            return "lost_create_closed"
        return "reserved"

    def _refuse_bind_pending(self, row):
        """ADR 0333: a call that needs the armed guardian's word (``import``, ``import_chunk``)
        on a ``bind_pending`` frame is refused ``guardian_unready`` (as ``ready``, ``reserve``
        and ``input_ticket`` are), not ``assignment_missing``: nothing is sealed or served."""
        if row["provider_id"] and not self.guardian.assigned(row["operation"]):
            raise ValueError("guardian_unready")

    def _frame_verdict(self, row):
        """Only the ``status`` string of ``_status(row)`` (``row`` already accounted): no cost,
        custody or diagnostic reads."""
        branch = self._frame_branch(row)
        if branch == "bound":
            return self.guardian.status(row["operation"])["status"]
        return "reconciled" if branch == "lost_create_closed" else "reserved"

    @staticmethod
    def _sighted(row) -> bool:
        """True when the reservation records any sighting: a bound allocation or machine, a run
        seen, accrual started, or an uncertain allocation."""
        return bool(
            row["allocation"]
            or row["machine"]
            or row["seen_running"]
            or row["seen_running_at"] is not None
            or row["first_running_at"] is not None
            or row["allocation_uncertain"]
        )

    def _status(self, row):
        self._account(row)
        row = self._row(row["reservation"])
        branch = self._frame_branch(row)
        if branch == BIND_PENDING:
            # ADR 0333: the group is recorded but the guardian has not armed it yet. Not armed,
            # not final: control keeps holding (and beating) until a pass or a bind arms it.
            status = dict(status="reserved", reason=BIND_PENDING, quarantine=True)
        elif branch == "bound":
            status = self.guardian.status(row["operation"])
            if status.get("never_allocated") and self._sighted(row):
                # ADR 0225: the reservation's own record shows a placement, a machine or a run
                # that the guardian's database did not: the marker is never passed through.
                status.pop("never_allocated")
        elif branch == "lost_create_closed":
            record = json.loads(row["lost_create_resolution"])
            # Terminal by definite absence, never a stop: nothing was created.
            status = dict(
                status="reconciled",
                reason={
                    "automatic": REASON_LOST_CREATE_ABSENT,
                    "create_rejected": REASON_CREATE_REJECTED_ABSENT,
                    "never_ready": REASON_NEVER_READY_ABSENT,
                    UNCONFIRMED_HELD_KIND: REASON_UNCONFIRMED_DEADLINE_HELD,
                }.get(
                    record["kind"],
                    REASON_OPERATOR_LOST_CREATE_HELD
                    if self._hold_floor(record)
                    else REASON_OPERATOR_LOST_CREATE_ABSENT,
                ),
                orphan=False,
                allocation_uncertain=False,
                manifest=None,
                cost="unknown",
                pending_exposure=True,
                node_writers="unknown",
                quarantine=True,
                lost_create=record,
                # ADR 0228: the late-group watch's named state and its failure clock.
                lost_create_watch=dict(
                    state=self._watch_state(row),
                    failing_since=row["watch_failing_since"],
                    clock_seconds=WATCH_READ_FAILURE_CLOCK_SECONDS,
                ),
            )
        else:
            status = dict(status="reserved", quarantine=True)
            if row["recovery"] and not row["allocation"]:
                # Fail closed until this instant; then absence must be proven.
                status["lost_create_eligible_at"] = self._lost_create_eligible_at(row)
            if row["create_rejection"]:
                status["create_rejection"] = json.loads(row["create_rejection"])
                status["create_rejected_eligible_at"] = self._rejection_eligible_at(row)
            elif (
                row["recovery"]
                and self._never_bound(row)
                and row["last_ready_at"] is None
                and not row["create_rejection_voided"]
            ):
                # Never admitted a create (ADR 0205): released after this instant on the
                # guardian's own absence reads.
                status["never_ready_eligible_at"] = row["heartbeat"] + NEVER_READY_SETTLE_SECONDS
            if row["recovery"] and self._never_bound(row):
                # ADR 0238: the lost-create absence clock and its named state.
                status["lost_create_absence"] = dict(
                    state=self._lost_create_state(row),
                    unconfirmed_since=row["absence_unconfirmed_since"],
                    reason=row["absence_unconfirmed_reason"],
                    clock_seconds=LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS,
                    # ADR 0288: when the guardian's own held close may apply (it still needs
                    # the needs-operator state and an unreadable, never a seen, group).
                    held_close_eligible_at=row["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS,
                )
        status["input_delivery"] = (
            self.inputs.status(row["operation"]) if self.inputs else dict(ticket_held=False)
        )
        # Custody work proper (not merely a run seen, nor the recovery a reallocation sets): the
        # workload began, an input was served, or an output was requested or written. A stop
        # before any of it is a provider-side interruption a fresh attempt can retry.
        status["custody_work_begun"] = bool(
            row["begun"]
            or row["output"]
            or row["input_requests"]
            or row["output_requests"]
            or (self.inputs is not None and self.inputs.served(row["operation"]))
        )
        # ADR 0160: the exact provider group this verdict is about (None before any bind), so a
        # caller can match a stop to the group control recorded and never to another one.
        status["provider_id"] = row["provider_id"]
        # ADR 0228: whether this frame's settled group was deleted (the receipt is an event).
        status["group_deleted"] = bool(row["group_deleted"])
        status.update(
            estimated_exposure_cents=row["accrued_cents"],
            actual_billed_cost_cents=None,
            published_hourly_rate_usd=row["rate"],
            rate_unknown=bool(row["rate_unknown"]),
            rate_read_retries=row["rate_read_retries"] or 0,
            provider_read_retries=row["provider_read_retries"] or 0,
            workload_read_failures=row["workload_read_failures"] or 0,
            # ADR 0315 amendment: input calls refused (503) on the platform's stale heartbeat.
            input_heartbeat_refusals=row["input_heartbeat_refusals"] or 0,
            last_refusal_read_failure=(
                None
                if row["last_refusal_read_failure"] is None
                else bool(row["last_refusal_read_failure"])
            ),
            last_workload_refusal=self._last_workload_refusal(row["reservation"]),
            # ADR 0315: when it was recorded (deduplicated: the first of its code in its
            # WORKLOAD_REFUSAL_DEDUP_SECONDS), so control can tie it to a provider read failure.
            last_workload_refusal_at=self._last_event_at(row["reservation"], "workload_refused"),
            # ADR 0293: the platform's own record that it answered this frame's workload late.
            workload_late=row["workload_late"] or 0,
            # ADR 0315 (B4): this frame's own workload connections, and the guardian-wide
            # header-alarm drops since it was first bound in this process (absent after a
            # restart: the in-memory baseline is gone).
            workload_connections=self._workload_connections(row),
            workload_late_at=row["workload_late_at"],
            workload_late_last=bool(row["workload_late_last"]),
            workload_late_lead_seconds=self._workload_late_lead(row),
            # ADR 0328: the guardian's own record of trouble on this frame's output calls.
            output_late=row.get("output_late") or 0,
            output_cut_off=row.get("output_cut_off") or 0,
            output_content_refused=row.get("output_content_refused") or 0,
            output_trouble_lead_seconds=self._lead_to_first_stop(row, row.get("output_trouble_at")),
            # ADR 0328: seconds from the last call refused on a failed provider read to the
            # first recorded stop, only while no content refusal followed that read failure.
            read_failure_lead_seconds=self._read_failure_lead(row),
            # Most recent ever (never cleared by later successful reads), with its time.
            last_rate_read_failure=self._last_event_detail(row["reservation"], "rate_read_failed"),
            last_rate_read_failure_at=self._last_event_at(row["reservation"], "rate_read_failed"),
            last_provider_read_failure=self._last_event_detail(
                row["reservation"], "provider_read_failed"
            ),
            last_provider_read_failure_at=self._last_event_at(
                row["reservation"], "provider_read_failed"
            ),
            **self._read_failure_diagnostics(row["reservation"], "provider_read_failed"),
            # A guardian pass that raised for this frame: the exception type name only.
            last_loop_frame_failure=self._last_event_detail(
                row["reservation"], "loop_frame_failed"
            ),
            last_loop_frame_failure_at=self._last_event_at(row["reservation"], "loop_frame_failed"),
            diagnostic_write_failures=self.diagnostic_write_failures,
            exposure_unknown=True,
            exposure_pending=True,
            budget_fenced=bool(row["budget_fenced"]),
            first_running_at=row["first_running_at"],
            # ADR 0292: the worst-case billed seconds still ahead that ``_budget`` charges at
            # "ready" and on every heartbeat, and whether a start was ever admitted.
            billed_remaining_seconds=max(0, self._billed_remaining(row)),
            start_admitted_at=row["start_admitted_at"],
            total_cap_cents=self.total_cap_cents,
            allocation_deadline_seconds=self.allocation_deadline_seconds,
            max_open_billable_frames=self.max_open_billable_frames,
            unseen_run_gap_seconds=self.unseen_run_gap_seconds,
            total_committed_cents=None,
            total_remaining_cents=None,
            escalation_pending=bool(row["escalation"]),
            financial_hard_cap=False,
        )
        if self.total_cap_cents is not None:
            committed = self._committed()
            status["total_committed_cents"] = format(committed, "f")
            status["total_remaining_cents"] = format(
                max(Decimal(0), Decimal(self.total_cap_cents) - committed), "f"
            )
        binding = CustodyBinding(**json.loads(row["binding"]))
        status["retained_output"] = self.custody.retained_metadata(binding, LEGACY_OUTPUT_NAME)
        status["retained_outputs"] = self.custody.retained_outputs(binding)
        status["allocation_uncertain"] = bool(row["allocation_uncertain"]) or status.get(
            "allocation_uncertain", False
        )
        # ADR 0041 section 7: the guardian's own append-only per-frame record (additive).
        status["frame_record"] = self._frame_record(row["reservation"], status)
        return status

    def _read_start_events(self, reservation):
        """After a stop whose cause is not ``output_retained``, read the group's system events
        once and keep closed tokens only (event names, exit codes, a machine count).

        The stop never waits on it: the guardian claims the single attempt durably, then the
        request runs on a short-lived daemon thread under the transport's own deadline, and a
        later pass (``_drain_start_events``, on the loop's own thread) records the closed
        result. A failed, slow or rate-limited (``log_quota_exhausted``) read is never repeated.
        The request limiter never drops it unrecorded: the read is binding (P1), its thread
        waits up to EVENTS_READ_WAIT_SECONDS for a slot, and a read that still has no slot is
        recorded as ``unavailable`` (a closed outcome in the frame record, never a silent gap).
        Nothing here raises."""
        try:
            self._drain_start_events()
            row = self._row(reservation)
            if not row["provider_id"] or not self.guardian.claim_start_events_read(
                row["operation"]
            ):
                return
            operation, provider_id = row["operation"], row["provider_id"]
            done = self._start_events_done

            def read():
                try:
                    if not SaladSafetyService._events_read_slot(self):
                        done.append((operation, empty_record("unavailable")))
                        return
                    observation = self._bounded_send(row, "read_events", provider_id).observation
                    record = dict(
                        outcome="empty" if observation.get("empty") else "read",
                        events=observation["events"],
                        exit_codes=observation["exit_codes"],
                        machines=observation["machines"],
                    )
                except ProviderUnknown as error:
                    record = empty_record(
                        "log_quota_exhausted" if error.detail == "rate_limited" else "unavailable"
                    )
                except Exception:
                    record = empty_record("unavailable")
                done.append((operation, record))

            thread = threading.Thread(target=read, name="start-events-read", daemon=True)
            self._start_events_threads.append(thread)
            thread.start()
        except Exception:
            self.diagnostic_write_failures += 1

    def _events_read_slot(self):
        """Wait (events-read thread only, never the loop) up to EVENTS_READ_WAIT_SECONDS for
        a P1 slot. False when there is still none: the caller records ``unavailable``."""
        limiter = getattr(self, "limiter", None)
        if limiter is None:
            return True
        try:
            deadline = self.limiter_monotonic() + EVENTS_READ_WAIT_SECONDS
            while not limiter.admit("P1"):
                if self.limiter_monotonic() >= deadline:
                    limiter.note_deferred("P1")
                    return False
                self.limiter_sleep(0.25)
        except Exception:
            return False
        return True

    def _drain_start_events(self):
        """Record the closed results of finished events reads (loop thread only)."""
        while self._start_events_done:
            operation, record = self._start_events_done.pop(0)
            try:
                self.guardian.record_start_events(operation, record)
                if nonzero_exit_codes(record):
                    # The post-stop read found a non-zero process exit the watch did not catch:
                    # one bounded container-log tail for the receipt (salad_container_log).
                    self._read_container_log(self._row(operation=operation))
            except Exception:
                self.diagnostic_write_failures += 1
        self._start_events_threads[:] = [t for t in self._start_events_threads if t.is_alive()]

    def _reconcile(self, row, attestation):
        """Operator recovery for an orphan the guardian may not self-confirm."""
        if type(attestation) is not str or not 1 <= len(attestation) <= 256:
            raise ValueError("attestation_required")
        if not row["provider_id"]:
            if self._lost_create_closed(row) and row["watch_needs_operator"]:
                # ADR 0228: the operator ends a needs-operator watch on a fresh absence read.
                self._clear_watch_needs_operator(row, attestation)
                return self._status(self._row(row["reservation"]))
            # Never-bound reservation: only the lost-create absence path applies.
            self._resolve_lost_create(row, attestation=attestation)
            return self._status(self._row(row["reservation"]))
        self._close_uncertain_stopped(row, attestation=attestation)
        return self._status(self._row(row["reservation"]))

    def _delete_settled_group(self, row):
        """ADR 0228: delete one settled frame's Salad container group, on control's request.

        Control asks only for a frame it settled (settlement receipt, nothing held, outputs
        collected and verified or nothing to collect, no lease, past its minimum age). The
        guardian then checks its own facts and refuses (a closed code, no side effect) unless ALL
        hold: the frame is bound; its guardian status is ``stopped`` (self-confirmed, never
        ``reconciled`` or ``unknown``) and was first recorded terminal at least
        SETTLED_GROUP_MIN_AGE_SECONDS ago (so the post-stop events and container-log reads are
        long done); no allocation uncertainty, cost escalation or held input; and a fresh exact
        read of the bound group shows it stopped, with zero (complete) instance counts, no
        instance and no pending change. Then one DELETE of the bound UUID is sent; any
        acknowledged 2xx is receipted (event and frame record, one transaction) and the receipt
        answers every later request without another provider call.

        A group the exact read (or the DELETE) finds already gone (a definite group-gone 404 on
        the bound UUID: deleted by hand, or by an earlier delete whose reply was lost) is the
        same idempotent success, receipted once with ``already_gone``. A failed or unconfirmed
        DELETE records the attempt and refuses; the group is kept for a later request."""
        if row["group_deleted"]:
            receipt = json.loads(row["group_deleted"])
            return dict(receipt, reservation=row["reservation"], deleted=True, already_deleted=True)
        provider_id = row["provider_id"]
        if not provider_id:
            raise ValueError("group_cleanup_unbound")
        try:
            status = self.guardian.status(row["operation"])
        except ValueError:
            raise ValueError("group_cleanup_not_stopped") from None
        if status["status"] != "stopped":
            raise ValueError("group_cleanup_not_stopped")
        if (
            status.get("allocation_uncertain")
            or row["allocation_uncertain"]
            or row["escalation"]
            or (self.inputs is not None and self.inputs.status(row["operation"]).get("ticket_held"))
        ):
            raise ValueError("group_cleanup_uncertain")
        terminal = self.db.execute(
            "SELECT MIN(at) FROM frame_records WHERE reservation=? AND kind='terminal'",
            (row["reservation"],),
        ).fetchone()[0]
        if terminal is None:
            # ADR 0238: a frame stopped without a ``terminal`` record (stopped before
            # records existed, or never asked for its status) is proven settled now by the
            # guardian's own ``stopped`` status above: its terminal row is recorded here, and its
            # minimum age runs from it. Never deleted before that age.
            self._frame_record(row["reservation"], status)
            raise ValueError("group_cleanup_too_recent")
        now = self.clock()
        if (
            terminal is None
            or not 0 <= now - terminal
            or now - terminal < (SETTLED_GROUP_MIN_AGE_SECONDS)
        ):
            raise ValueError("group_cleanup_too_recent")
        gone = False
        try:
            with self._calling("delete"):
                result = self._send(row, "read_instance", provider_id)
        except ProviderUnknown as error:
            if error.reason != "group_gone":
                raise ValueError("group_cleanup_read_failed") from None
            gone, result = True, None
        except Exception:
            raise ValueError("group_cleanup_read_failed") from None
        if not gone:
            self._require_stopped_empty(result, provider_id)
            try:
                sent = self._send(row, "delete", provider_id)
                o = sent.observation if type(sent.observation) is dict else {}
                same = normalized_uuid(o.get("provider_id") or "") == provider_id
                response = o.get("response_status")
                if same and response == 404 and o.get("already_gone") is True:
                    gone = True
                accepted = gone or (
                    same and sent.status in {"pending", "observed"} and response in {200, 202, 204}
                )
            except Exception:
                accepted, response = False, None
            if not accepted:
                with self.db:
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,?,?)",
                        (
                            row["reservation"],
                            row["operation"],
                            now,
                            "settled_group_delete_unconfirmed",
                            json.dumps(dict(provider_id=provider_id), sort_keys=True),
                        ),
                    )
                raise ValueError("group_cleanup_delete_unconfirmed")
        group = RemoteProposal.model_validate_json(row["proposal"]).selection.salad.group
        receipt = dict(
            provider_id=provider_id,
            group=group,
            response_status=404 if gone else response,
            already_gone=gone,
            deleted_at=now,
            read=dict(state="gone")
            if gone
            else dict(state="stopped", instances=0, pending_change=False),
            accrued_cents=row["accrued_cents"],
        )
        text = json.dumps(receipt, sort_keys=True)
        # One transaction: the event, the frame-record row and the stored receipt (with the
        # event's sequence and digest) commit together or not at all.
        with self.db:
            sequence = self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (row["reservation"], row["operation"], now, "settled_group_deleted", text),
            ).lastrowid
            self._frame_note(row["reservation"], "settled_group_deleted", receipt, once=True)
            receipt.update(
                event_sequence=sequence,
                event_digest=hashlib.sha256(text.encode()).hexdigest(),
            )
            changed = self.db.execute(
                "UPDATE reservations SET group_deleted=? WHERE reservation=? "
                "AND group_deleted IS NULL",
                (json.dumps(receipt, sort_keys=True), row["reservation"]),
            ).rowcount
            if changed != 1:
                raise ValueError("group_cleanup_uncertain")  # rolls the event back
        return dict(receipt, reservation=row["reservation"], deleted=True, already_deleted=False)

    @staticmethod
    def _require_stopped_empty(result, provider_id):
        """The fresh exact read before a delete: the bound UUID, stopped, complete zero counts,
        no instance and no pending change; else the closed refusal that says which."""
        o = result.observation
        if result.status != "observed" or type(o) is not dict:
            raise ValueError("group_cleanup_read_failed")
        try:
            same = normalized_uuid(o.get("provider_id") or "") == provider_id
        except Exception:
            same = False
        if not same:
            raise ValueError("group_cleanup_uncertain")
        counts = o.get("instance_status_counts")
        if (
            type(counts) is not dict
            or set(counts) != _COUNT_KEYS
            or not all(type(v) is int for v in counts.values())
            or o.get("instance_counts_complete", True) is not True
        ):
            raise ValueError("group_cleanup_uncertain")
        if o.get("instances") or any(counts.values()):
            raise ValueError("group_cleanup_has_instances")
        if o.get("state") != "stopped" or o.get("pending_change") is not False:
            raise ValueError("group_cleanup_not_stopped")

    def _close_uncertain_stopped(self, row, *, attestation=None):
        """Close an uncertain orphan once a fresh exact provider read shows it stopped.

        Shared by the operator reconcile (with an attestation) and the loop's
        automatic provider-confirmed close (attestation None). The provider's own
        read is authoritative for what it runs and bills, so this freezes accrual
        and releases the orphan fence; it never seals custody or accepts output.
        Every refusal raises before any side effect.
        """
        status = self.guardian.status(row["operation"])
        # Only an uncertain allocation needs this. An ordinary stop
        # reaches exact terminal (and keeps its retained output importable) by itself.
        if (
            status["status"] in {"stopped", "reconciled"}
            or not (status["allocation_uncertain"] or row["allocation_uncertain"])
            or (status["reason"] == "armed" and not row["recovery"])
        ):
            raise ValueError("reconcile_not_applicable")
        # Fresh exact provider read by this service; caller claims are not evidence.
        with self._calling("close_check"):
            observation, *_ = self._provider(row)
        counts = observation.get("instance_status_counts")
        if not (
            observation.get("state") == "stopped"
            and type(counts) is dict
            and set(counts)
            == {"allocating_count", "creating_count", "running_count", "stopping_count"}
            and all(type(v) is int and v == 0 for v in counts.values())
            and observation.get("pending_change") is False
            and not observation.get("instances")
            # Counts Salad did not send (the transport zero-fills a CPU group's omissions) are
            # never evidence that no instance runs (ADR 0071).
            and observation.get("instance_counts_complete", True) is True
        ):
            raise ValueError("reconcile_requires_exact_stopped_group")
        # Freeze the estimate through now; reconciled operations stop accruing.
        self._account(row, force=True)
        # Writers close BEFORE the reconcile commits: a custody failure leaves the
        # operation unreconciled (and retried), never reconciled with writers open.
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        self.guardian.reconcile(  # raises before any side effect
            row["operation"],
            reason=RECONCILE_PROVIDER if attestation is None else RECONCILE_OPERATOR,
        )
        if attestation is not None:
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET reconciled_attestation=? WHERE reservation=?",
                    (hashlib.sha256(attestation.encode()).hexdigest(), row["reservation"]),
                )

    @staticmethod
    def _lost_create_eligible_at(row):
        """Earliest instant the lost-create absence reads may make a never-bound frame terminal.

        The route deadline + LOST_CREATE_MARGIN_SECONDS bounds the last create the trusted server
        could have been admitted to send, because ``ready`` is refused at the stop deadline.
        ADR 0288: ``ready`` is also refused once recovery is set, and recovery is never cleared,
        so for a recovering frame its recorded ``last_ready_at`` is the last admission there can
        ever be. The same margin after it covers the same dispatch chain and late provider
        materialisation, without waiting out a long route window the stop has already ended.
        Never earlier than the deadline path for a frame that is not recovering."""
        anchor = row["deadline"]
        if row["recovery"] and row["last_ready_at"] is not None:
            anchor = min(anchor, row["last_ready_at"])
        return anchor + LOST_CREATE_MARGIN_SECONDS

    def _unconfirmed_held_refusal(self, row, now):
        """ADR 0288: None when the guardian may close this frame held; else the closed reason.

        Only a never-bound recovering frame in the needs-operator lost-create state (its absence
        unprovable for the whole unconfirmed clock) whose last unconfirmed reason is a failed or
        incomplete read, never a group seen or listed under its name, whose fast release was
        never voided by such a sighting, and only on the guardian's clock past route deadline +
        UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS."""
        if not self._never_bound(row) or not row["recovery"]:
            return "held_close_not_applicable"
        if row["create_rejection_voided"]:
            return "held_close_group_seen"
        if not row["absence_needs_operator"]:
            return "held_close_clock_running"
        if row["absence_unconfirmed_reason"] not in UNCONFIRMED_HELD_REASONS:
            return "held_close_group_seen"
        if now < row["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS:
            return "held_close_margin_pending"
        if self._listed_present(row):
            return "held_close_group_seen"
        return None

    def _close_unconfirmed_held(self, row, now):
        """ADR 0288: close a never-bound recovering frame whose absence stayed unprovable.

        Recorded as a lost-create resolution of kind ``unconfirmed_deadline_held`` (verdict
        ``reconciled``, reason ``unconfirmed_deadline_held``) carrying the never-0-cent marker:
        the billing bound is the frame's per-run cap (its hold), never an amount anyone names,
        and the hold stays committed (``_late_watch_held``). The late-group watch keeps reading
        the reserved name: a group seen later voids the close and is bound and stopped as any
        late group, and a watch that cannot read for its clock counts the frame open again.
        Returns True when it closed; refusals are noted once per reason and change nothing."""
        refusal = self._unconfirmed_held_refusal(row, now)
        if refusal is not None:
            if refusal not in {"held_close_clock_running", "held_close_margin_pending"}:
                self._note_refusal(row["reservation"], ValueError(refusal))
            return False
        cap = row["cost_cap"]
        if cap is None:
            proposal = RemoteProposal.model_validate_json(row["proposal"])
            cap = proposal.selection.salad.execution.max_cost_cents
        record = dict(
            kind=UNCONFIRMED_HELD_KIND,
            attestation=UNCONFIRMED_HELD_KIND,
            resolved_at=now,
            deadline=row["deadline"],
            margin_seconds=UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS,
            name_read="unconfirmed",
            list_read="unconfirmed",
            unconfirmed_reason=row["absence_unconfirmed_reason"],
            accrued_cents=row["accrued_cents"],
            absence_unconfirmed_since=row["absence_unconfirmed_since"],
            needs_operator=True,
            last_ready_at=row["last_ready_at"],
            zero_cost_refused=True,
            settle_floor="hold",
            billing_bound="per_run_cap",
            billing_bound_cents=str(cap),
        )
        detail = json.dumps(record, sort_keys=True)
        with self.db:
            changed = self.db.execute(
                "UPDATE reservations SET lost_create_resolution=?,absence_unconfirmed_since=NULL,"
                "absence_needs_operator=0 WHERE reservation=? AND recovery=1 "
                "AND absence_needs_operator=1 AND create_rejection_voided=0 "
                "AND provider_id IS NULL AND allocation IS NULL AND machine IS NULL "
                "AND lost_create_resolution IS NULL AND first_running_at IS NULL "
                "AND begun=0 AND output=0 AND seen_running=0 AND allocation_uncertain=0",
                (detail, row["reservation"]),
            ).rowcount
            if changed != 1:
                return False
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (row["reservation"], row["operation"], now, "unconfirmed_deadline_held", detail),
            )
            self._frame_note(
                row["reservation"], "lost_create_held", {"kind": UNCONFIRMED_HELD_KIND}, once=True
            )
        if self.inputs:
            self.inputs.drop(row["operation"])
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        return True

    @staticmethod
    def _never_bound(row):
        return not (
            row["provider_id"]
            or row["allocation"]
            or row["machine"]
            or row["lost_create_resolution"]
            or row["begun"]
            or row["output"]
            or row["seen_running"]
            or row["first_running_at"] is not None
            or row["allocation_uncertain"]
        )

    @staticmethod
    def _rejection_eligible_at(row):
        """Earliest fast-release instant: settle after max(report, last ready).

        None means no fast release: only the route deadline + LOST_CREATE_MARGIN_SECONDS path.
        A control-unclaimed report (``release_unclaimed``) on a frame never admitted ``ready``
        is eligible at once: no create could have been sent, and the recovery set with the
        report refuses any later ``ready``. On a ready-admitted frame it gets no fast release:
        control's "no claim" is not Salad's rejection, and a create our client gave up on can
        still complete, which is what the deadline margin covers."""
        if not row["create_rejection"] or row["create_rejection_voided"]:
            return None
        record = json.loads(row["create_rejection"])
        reported = record["reported_at"]
        if record.get("source") == UNCLAIMED_SOURCE:
            return reported if row["last_ready_at"] is None else None
        return max(reported, row["last_ready_at"] or reported) + CREATE_REJECTED_SETTLE_SECONDS

    def _fence(self, row):
        """Stop-only fence, as ``cancel``: recovery set, inputs dropped, writers closed."""
        if self.inputs:
            self.inputs.drop(row["operation"])
        with self.db:
            self.db.execute(
                "UPDATE reservations SET recovery=1 WHERE reservation=?", (row["reservation"],)
            )
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        if row["provider_id"]:
            self._cancel(row["operation"])

    def _create_rejected(self, row, rejection):
        """Trusted-server report that the create was cleanly rejected (400/422).

        Fences at once (stop-only recovery, writers closed, inputs dropped) and
        records the bounded summary. It is a request, not evidence: the release is
        ``_resolve_lost_create(rejected=True)`` on the guardian's own reads. The
        first report is kept. A report for a bound or otherwise used reservation,
        one with no earlier ``ready`` admission (so no create could have been sent),
        or one whose earlier fast release was voided is refused after fencing.
        """
        summary = self._rejection_summary(rejection)
        now = self.clock()
        if (
            not self._never_bound(row)
            or row["create_rejection_voided"]
            or row["last_ready_at"] is None
            or now < row["last_ready_at"]
        ):
            self._fence(row)
            raise ValueError("create_rejection_not_applicable")
        record = dict(reported_at=now, **summary)
        if self.inputs:
            self.inputs.drop(row["operation"])
        with self.db:
            changed = self.db.execute(
                "UPDATE reservations SET recovery=1,create_rejection=? WHERE reservation=? "
                "AND create_rejection IS NULL AND create_rejection_voided=0 "
                "AND provider_id IS NULL AND allocation IS NULL "
                "AND machine IS NULL AND lost_create_resolution IS NULL "
                "AND first_running_at IS NULL AND begun=0 AND output=0 AND seen_running=0 "
                "AND allocation_uncertain=0",
                (json.dumps(record, sort_keys=True), row["reservation"]),
            ).rowcount
            if changed:
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (
                        row["reservation"],
                        row["operation"],
                        now,
                        "create_rejection_reported",
                        json.dumps(record, sort_keys=True),
                    ),
                )
                self._frame_note(
                    row["reservation"], "create_rejected", {"reported_at": now}, once=True
                )
            else:
                self.db.execute(
                    "UPDATE reservations SET recovery=1 WHERE reservation=?", (row["reservation"],)
                )
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        return self._status(self._row(row["reservation"]))

    def _release_unclaimed(self, row, proof):
        """Control's report that it holds no create or start claim for this operation.

        Like ``_create_rejected`` it is a request, never evidence: it fences at once (stop-only
        recovery, writers closed, inputs dropped) and records the proof as a create rejection
        with source ``control_unclaimed``. A frame never admitted ``ready`` is then released
        only on the guardian's own exact-name 404 and complete project-list reads
        (``_resolve_lost_create(rejected=True)``), without waiting for the route deadline. A
        ready-admitted frame gets no fast release: it stays open and counted until route
        deadline + LOST_CREATE_MARGIN_SECONDS (``_rejection_eligible_at``). A reservation that
        was ever bound, allocated, begun, run or output, or whose fast release was voided by a
        group seen under its name, is fenced and refused: its frame stays open (fail closed).
        Idempotent: the first report is kept; a released frame answers with its status."""
        if (
            type(proof) is not dict
            or set(proof) != {"proof", "reason"}
            or proof["proof"] != UNCLAIMED_PROOF
            or type(proof["reason"]) is not str
            or proof["reason"] not in UNCLAIMED_REASONS
        ):
            raise ValueError("invalid_admin_request")
        if self._lost_create_closed(row):
            return self._status(row)
        if not self._never_bound(row) or row["create_rejection_voided"]:
            self._fence(row)
            raise ValueError("release_unclaimed_not_applicable")
        now = self.clock()
        record = dict(
            reported_at=now,
            status=0,  # control holds no create claim: none was sent by it
            title=UNCLAIMED_PROOF,
            detail=proof["reason"],
            error_fields=[],
            source=UNCLAIMED_SOURCE,
        )
        if self.inputs:
            self.inputs.drop(row["operation"])
        with self.db:
            changed = self.db.execute(
                "UPDATE reservations SET recovery=1,create_rejection=? WHERE reservation=? "
                "AND create_rejection IS NULL AND create_rejection_voided=0 "
                "AND provider_id IS NULL AND allocation IS NULL "
                "AND machine IS NULL AND lost_create_resolution IS NULL "
                "AND first_running_at IS NULL AND begun=0 AND output=0 AND seen_running=0 "
                "AND allocation_uncertain=0",
                (json.dumps(record, sort_keys=True), row["reservation"]),
            ).rowcount
            if changed:
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (
                        row["reservation"],
                        row["operation"],
                        now,
                        "unclaimed_release_requested",
                        json.dumps(record, sort_keys=True),
                    ),
                )
                self._frame_note(
                    row["reservation"],
                    "unclaimed_release_requested",
                    {"reason": proof["reason"]},
                    once=True,
                )
            else:
                self.db.execute(
                    "UPDATE reservations SET recovery=1 WHERE reservation=?", (row["reservation"],)
                )
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        current = self._row(row["reservation"])
        eligible = self._rejection_eligible_at(current)
        if eligible is not None and self.clock() >= eligible and not current["provider_id"]:
            # The guardian's own reads decide now, not the next loop pass.
            try:
                self._resolve_lost_create(current, rejected=True)
            except Exception as error:  # stays reserved and blocking; the loop retries
                self._note_refusal(row["reservation"], error)
        return self._status(self._row(row["reservation"]))

    def _note_refusal(self, reservation, error):
        """Receipt a refused release once per closed reason (frame record); never raises."""
        try:
            with self.db:
                self._frame_note(
                    reservation,
                    "release_refused",
                    {"reason": self._refusal_reason(error)},
                    once=True,
                )
        except Exception:
            self.diagnostic_write_failures += 1

    @staticmethod
    def _refusal_reason(error):
        """A closed reason token: the service's own ValueError code, else a fixed token."""
        text = str(error)
        if (
            type(error) is ValueError
            and len(text) <= 64
            and re.fullmatch(r"[a-z_][a-z0-9_]*", text)
        ):
            return text
        return "release_read_failed"

    def _close_frame(self, row):
        """Control's settle hook for a BOUND frame: stop it and close it now if this service's
        own exact provider read shows the group stopped, instead of waiting for the loop.

        Fences (stop-only recovery, stop requested; first cause ``control_cancel``), ticks the
        guardian and tries ``_close_uncertain_stopped``. A group not read as exactly stopped
        leaves the frame open and fenced, with the refusal receipted once. It never releases a
        frame with a live or unconfirmed resource. A never-bound frame is refused (use
        ``release_unclaimed``). Idempotent: a closed frame answers with its status.

        ADR 0333: a ``bind_pending`` frame (group recorded, assignment not armed yet) is fenced
        the same way (first cause ``control_cancel``, recovery, writers closed, inputs dropped)
        and answers its ``reserved`` / ``bind_pending`` status; there is no guardian to tick
        yet. The next loop pass arms it stop-only under recovery and stops the exact group, and
        a later ``close_frame`` takes the bound path."""
        if self._lost_create_closed(row):
            return self._status(row)
        if self._never_bound(row) or not row["provider_id"]:
            raise ValueError("close_frame_not_applicable")
        if self._frame_branch(row) == BIND_PENDING:
            with self.db:
                self._first_recovery_cause(row["reservation"], "control_cancel")
            self._fence(row)
            return self._status(self._row(row["reservation"]))
        if self.guardian.status(row["operation"])["status"] in {"stopped", "reconciled"}:
            return self._status(row)
        with self.db:
            self._first_recovery_cause(row["reservation"], "control_cancel")
        self._fence(row)
        row = self._row(row["reservation"])
        try:
            self.guardian.tick(row["operation"])
            if self.guardian.status(row["operation"])["status"] not in {"stopped", "reconciled"}:
                self._close_uncertain_stopped(row)
        except Exception as error:  # still running, unreadable or ambiguous: stays open
            self._note_refusal(row["reservation"], error)
        return self._status(self._row(row["reservation"]))

    @staticmethod
    def _rejection_summary(rejection):
        """Re-validate the caller's summary: closed keys, bounded printable text."""
        if (
            type(rejection) is not dict
            or set(rejection) != {"status", "title", "detail", "error_fields"}
            or type(rejection["status"]) is not int
            # 400/422: a clean ProblemDetails rejection; 0: the create was never sent.
            or rejection["status"] not in {0, 400, 422}
            or type(rejection["error_fields"]) is not list
            or len(rejection["error_fields"]) > 16
            or None in rejection["error_fields"]
        ):
            raise ValueError("invalid_admin_request")
        for value in (rejection["title"], rejection["detail"], *rejection["error_fields"]):
            if value is not None and (
                type(value) is not str or len(value) > 200 or not value.isprintable()
            ):
                raise ValueError("invalid_admin_request")
        # ADR 0235: a status-0 (never sent) report's detail is a closed pre-send token, stored
        # with the report so each producer (transport class or server refusal) stays distinct.
        if rejection["status"] == 0 and rejection["detail"] not in PRESEND_DETAILS | {None}:
            raise ValueError("invalid_admin_request")
        return dict(rejection)

    def _never_ready_eligible(self, row, now):
        """True when the never-ready fast release may be tried (ADR 0205): a never-bound
        reservation in recovery that never admitted a create, whose fast release was never
        voided by a group seen under its name, past its settle after the last heartbeat."""
        return bool(
            self._never_bound(row)
            and row["recovery"]
            and row["last_ready_at"] is None
            and not row["create_rejection"]
            and not row["create_rejection_voided"]
            and now >= row["heartbeat"] + NEVER_READY_SETTLE_SECONDS
        )

    def _note_group_list_full(self, row):
        """Operator-visible, closed note (once per reservation) that the project group list
        is full (100+ groups, no documented paging), so no automatic release can prove
        absence and this frame waits for an operator reconcile. Never releases anything."""
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM events WHERE reservation=? AND kind='project_group_list_full'",
                (row["reservation"],),
            ).fetchone():
                return
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (
                    row["reservation"],
                    row["operation"],
                    self.clock(),
                    "project_group_list_full",
                    json.dumps(dict(count_bucket="100_plus", list_read="absent_partial")),
                ),
            )

    def _resolve_lost_create(self, row, *, attestation=None, rejected=False, never_ready=False):
        """Make a never-bound recovering reservation terminal on proven absence.

        Automatic (attestation None) and operator paths share every precondition:
        recovery set, no provider_id/allocation/machine/begin/run/output ever
        recorded, now >= ``_lost_create_eligible_at`` (ADR 0288), and a fresh
        authenticated read of the exact reserved name returning a definite 404. That
        404's body is the same for a missing project, so both paths also need a
        project group-list read (HTTP 200, well-formed) without the name: a complete
        page for the automatic path, a reached page (100+ items allowed) for the
        operator. A failed list read or a listed group refuses both.
        Any failure raises before a side effect, leaving the reservation blocking.

        ``rejected`` is the create-rejected path: the trusted server reported a clean
        400/422 rejection (``create_rejection``), so the deadline margin is replaced by
        CREATE_REJECTED_SETTLE_SECONDS after max(report, last ready); a voided fast
        release never applies again. Every other precondition and
        both reads are the automatic path's, with a complete-page list read.

        ``never_ready`` is the never-admitted path (ADR 0205): the reservation never answered
        "ready", so no create can have been sent for it, and the margin is replaced by
        NEVER_READY_SETTLE_SECONDS after its last heartbeat (``_never_ready_eligible``). Every
        other precondition and both reads are the automatic path's.
        """
        if not self._never_bound(row) or not row["recovery"]:
            raise ValueError("reconcile_not_applicable")
        now = self.clock()
        rejection = json.loads(row["create_rejection"]) if row["create_rejection"] else None
        if never_ready:
            if attestation is not None or rejected:
                raise ValueError("reconcile_not_applicable")
            if not self._never_ready_eligible(row, now):
                raise ValueError("never_ready_settle_pending")
        elif rejected:
            eligible = self._rejection_eligible_at(row)
            if attestation is not None or eligible is None:
                raise ValueError("reconcile_not_applicable")
            if now < eligible:
                raise ValueError("create_rejection_settle_pending")
        elif now < self._lost_create_eligible_at(row):
            raise ValueError("lost_create_margin_pending")
        # ADR 0238: the closed reason of an unconfirmed absence, for the loop's clock.
        self._absence_unconfirmed_reason = "read_failed"
        try:
            o = self._absence_observation(row)
        except Exception:
            # Transport error, timeout, 5xx or an unusable credential: never absence.
            raise ValueError("lost_create_absence_unconfirmed") from None
        if (
            type(o) is not dict
            or o.get("group_not_found") is not True
            or o.get("list_read") not in {"absent", "absent_partial", "present", "unavailable"}
        ):
            self._absence_unconfirmed_reason = (
                "group_seen"
                if type(o) is dict and o.get("group_not_found") is False
                else "malformed"
            )
            raise ValueError("lost_create_absence_unconfirmed")
        if o["list_read"] == "present":
            self._absence_unconfirmed_reason = "group_listed"
            raise ValueError("lost_create_group_listed")
        self._absence_unconfirmed_reason = {
            "absent_partial": "list_partial",
            "unavailable": "list_unavailable",
        }.get(o["list_read"])
        # Automatic: a complete page proves absence. Operator: the list read must still
        # have reached the project (a well-formed page, 100+ items allowed).
        if o["list_read"] == "absent_partial" and attestation is None:
            self._note_group_list_full(row)
        accepted = {"absent"} if attestation is None else {"absent", "absent_partial"}
        if o["list_read"] not in accepted:
            raise ValueError("lost_create_absence_unconfirmed")
        now = self.clock()
        if rejected:
            kind, label = "create_rejected", "create_rejected_absent"
        elif never_ready:
            kind, label = "never_ready", "never_ready_absent"
        elif attestation is None:
            kind, label = "automatic", "lost_create_absent"
        else:
            kind = "operator"
            label = "sha256:" + hashlib.sha256(attestation.encode()).hexdigest()
        record = dict(
            kind=kind,
            attestation=label,
            resolved_at=now,
            deadline=row["deadline"],
            margin_seconds=(
                CREATE_REJECTED_SETTLE_SECONDS
                if rejected
                else NEVER_READY_SETTLE_SECONDS
                if never_ready
                else LOST_CREATE_MARGIN_SECONDS
            ),
            name_read="not_found",
            list_read=o["list_read"],
            accrued_cents=row["accrued_cents"],
        )
        if rejected:
            record["rejection"] = rejection
        if row["absence_needs_operator"] or row["absence_unconfirmed_since"] is not None:
            # ADR 0238: the resolution ends the unconfirmed clock (and a needs-operator state).
            record["absence_unconfirmed_since"] = row["absence_unconfirmed_since"]
            record["needs_operator"] = bool(row["absence_needs_operator"])
        if o["list_read"] == "absent_partial" and row["last_ready_at"] is not None:
            # ADR 0238 (sent-create rule): a partial list never proves a create that may have been
            # sent (a ``ready`` was admitted) did not bill. The attestation settles at the
            # frame's hold, never at 0 cents, and the hold stays committed for the watch.
            record["zero_cost_refused"] = True
            record["settle_floor"] = "hold"
        detail = json.dumps(record, sort_keys=True)
        with self.db:
            changed = self.db.execute(
                "UPDATE reservations SET lost_create_resolution=?,reconciled_attestation="
                "COALESCE(?,reconciled_attestation),absence_unconfirmed_since=NULL,"
                "absence_needs_operator=0 WHERE reservation=? AND recovery=1 "
                "AND provider_id IS NULL AND allocation IS NULL AND machine IS NULL "
                "AND lost_create_resolution IS NULL AND first_running_at IS NULL "
                "AND begun=0 AND output=0 AND seen_running=0 AND allocation_uncertain=0"
                + (
                    " AND create_rejection IS NOT NULL AND create_rejection_voided=0"
                    if rejected
                    else " AND last_ready_at IS NULL AND create_rejection IS NULL "
                    "AND create_rejection_voided=0"
                    if never_ready
                    else ""
                ),
                (
                    detail,
                    None if attestation is None else record["attestation"][7:],
                    row["reservation"],
                ),
            ).rowcount
            if changed != 1:
                raise ValueError("reconcile_not_applicable")
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (
                    row["reservation"],
                    row["operation"],
                    now,
                    "create_rejected_absent_reconciled"
                    if rejected
                    else "never_ready_absent_reconciled"
                    if never_ready
                    else "lost_create_absent_reconciled"
                    if attestation is None
                    else "operator_lost_create_held_reconciled"
                    if record.get("zero_cost_refused")
                    else "operator_lost_create_absent_reconciled",
                    detail,
                ),
            )
            self._frame_note(
                row["reservation"],
                "lost_create_held" if record.get("zero_cost_refused") else "lost_create_absent",
                {"kind": record["kind"]},
                once=True,
            )
        if self.inputs:
            self.inputs.drop(row["operation"])
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))

    def _watch_lost_create(self, row, now):
        """Late-group watch (ADR 0228): a group seen under the name voids; a failed read keeps.

        A group listed in the pass's shared project list, or a 200/202 on the exact name, clears
        the resolution, so the fence blocks again; the ordinary loop then binds and stops it, or
        re-resolves only after a fresh definite absence (with the same path's preconditions).
        Only a group actually seen voids a create-rejected fast release for good.
        A complete shared list without the name decides the frame without its own read; a
        partial or failed list leaves it the exact-name read (one per pass, the absence slot).
        A partial list never counts as absence: with a 404 on the exact name the resolution is
        kept, as before. A read that failed, timed out or was malformed learned nothing about
        the provider: the resolution is kept and the read is retried every
        LOST_CREATE_READ_SECONDS on a bounded clock (``_watch_read_failed``), never voided."""
        reservation = row["reservation"]
        try:
            # The guardian's own credential not being ready (a restart, a rotation) means no
            # read was made: the resolution stands and the read is retried shortly.
            self._credential()
        except Exception:
            self.next_absence[reservation] = now + LOST_CREATE_READ_SECONDS
            return
        outcome = self._watch_read(row)
        if outcome == "deferred":
            # Still due: a later pass reads it. A read deferred a whole watch interval past its
            # due time counts on the failure clock (never voids), so a pass budget that is
            # always spent cannot leave the frame unread without reaching needs_operator.
            due = self.next_absence.get(reservation, now)
            if now - due >= LOST_CREATE_WATCH_INTERVAL_SECONDS:
                self._watch_read_failed(row, now)
            return
        if outcome == "absent":
            self.next_absence[reservation] = now + LOST_CREATE_WATCH_INTERVAL_SECONDS
            self._watch_read_ok(row, now)
            return
        if outcome == "failed":
            self.next_absence[reservation] = now + LOST_CREATE_READ_SECONDS
            self._watch_read_failed(row, now)
            return
        with self.db:
            self.db.execute(
                # A group seen under the name voids the create-rejected fast path for
                # good: only the deadline + margin path can resolve it again.
                "UPDATE reservations SET lost_create_resolution=NULL,watch_failing_since=NULL,"
                "watch_needs_operator=0,create_rejection=NULL,create_rejection_voided=1"
                " WHERE reservation=?",
                (reservation,),
            )
            # Recorded before any bind attempt, so the void is visible even if it fails.
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (
                    reservation,
                    row["operation"],
                    now,
                    "lost_create_late_group_observed",
                    row["lost_create_resolution"],
                ),
            )
        self.next_absence[reservation] = now + LOST_CREATE_READ_SECONDS
        try:
            self._provider(row)
            bound = self._row(reservation)
            self.guardian.arm(self._assignment(bound), stop_only=True)
            self._cancel(bound["operation"])
        except Exception:
            pass  # unresolved again: the ordinary recovery loop keeps trying

    def _watch_read(self, row):
        """One watch observation of ``row``'s reserved name: "absent" (no group seen by a
        successful read), "present" (a group seen), "failed" (a read was made and proved
        nothing) or "deferred" (no read this pass: the slot or the pass budget is spent)."""
        name = RemoteProposal.model_validate_json(row["proposal"]).selection.salad.group
        if self._shares_list(row):
            listing = self._shared_list(row)
            if listing["list_read"] == "deferred":
                return "deferred"
            if name in listing["names"]:
                return "present"
            if listing["list_read"] == "complete":
                return "absent"
            # Partial or failed list: never absence. The exact name decides.
            if not self._absence_read_slot():
                return "deferred"
            try:
                result = self._send(row, "read_name")
            except Exception:
                return "failed"
            o = result.observation
            if (
                result.status != "observed"
                or type(o) is not dict
                or type(o.get("group_not_found")) is not bool
            ):
                return "failed"
            return "absent" if o["group_not_found"] else "present"
        if not self._absence_read_slot():
            return "deferred"
        try:
            result = self._send(row, "read_absence")
        except Exception:
            return "failed"
        o = result.observation
        if result.status != "observed" or type(o) is not dict:
            return "failed"
        if o.get("group_not_found") is False or o.get("list_read") == "present":
            return "present"
        if o.get("group_not_found") is True and o.get("list_read") in {
            "absent",
            "absent_partial",
            "unavailable",
        }:
            return "absent"
        return "failed"

    def _watch_state(self, row):
        """The named watch state of a lost-create-closed frame (WATCH_STATES)."""
        if row["watch_needs_operator"]:
            return "needs_operator"
        return "retrying" if row["watch_failing_since"] is not None else "ok"

    def _watch_read_ok(self, row, now):
        """A successful watch read ends a run of failed ones (and a needs-operator state)."""
        if row["watch_failing_since"] is None and not row["watch_needs_operator"]:
            return
        detail = json.dumps(
            dict(
                failing_since=row["watch_failing_since"],
                needs_operator=bool(row["watch_needs_operator"]),
            ),
            sort_keys=True,
        )
        with self.db:
            self.db.execute(
                "UPDATE reservations SET watch_failing_since=NULL,watch_needs_operator=0 "
                "WHERE reservation=?",
                (row["reservation"],),
            )
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (row["reservation"], row["operation"], now, "lost_create_watch_recovered", detail),
            )

    def _watch_read_failed(self, row, now):
        """Keep the resolution after a failed watch read and run its bounded clock: the first
        failure starts it, a deduplicated event records the failures, and once it has run
        WATCH_READ_FAILURE_CLOCK_SECONDS the frame enters ``needs_operator`` (event and frame
        record, once): it counts as an open frame again until a read succeeds or an operator
        reconciles it. Never an unknown state without a clock."""
        reservation = row["reservation"]
        since = row["watch_failing_since"]
        if since is None or not 0 <= now - since:
            since = now  # a clock that went back restarts the run, never shortens it to zero
        last = self.db.execute(
            "SELECT at FROM events WHERE reservation=? AND kind='lost_create_watch_read_failed' "
            "ORDER BY sequence DESC LIMIT 1",
            (reservation,),
        ).fetchone()
        expired = now - since >= WATCH_READ_FAILURE_CLOCK_SECONDS
        with self.db:
            self.db.execute(
                "UPDATE reservations SET watch_failing_since=? WHERE reservation=?",
                (since, reservation),
            )
            if not (last and 0 <= now - last[0] < WORKLOAD_REFUSAL_DEDUP_SECONDS):
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (
                        reservation,
                        row["operation"],
                        now,
                        "lost_create_watch_read_failed",
                        json.dumps(dict(failing_since=since), sort_keys=True),
                    ),
                )
            if expired and not row["watch_needs_operator"]:
                self.db.execute(
                    "UPDATE reservations SET watch_needs_operator=1 WHERE reservation=?",
                    (reservation,),
                )
                detail = dict(failing_since=since, clock_seconds=WATCH_READ_FAILURE_CLOCK_SECONDS)
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (
                        reservation,
                        row["operation"],
                        now,
                        "lost_create_watch_needs_operator",
                        json.dumps(detail, sort_keys=True),
                    ),
                )
                self._frame_note(reservation, "lost_create_watch_needs_operator", detail)

    def _clear_watch_needs_operator(self, row, attestation):
        """Operator reconcile of a needs-operator watch: a fresh exact-name 404 and a reached
        project list without the name (100+ items allowed, as the operator lost-create path)
        clear the state, recorded with the attestation's digest. Anything else refuses."""
        try:
            o = self._absence_observation(row)
        except Exception:
            raise ValueError("lost_create_absence_unconfirmed") from None
        if o.get("group_not_found") is not True or o.get("list_read") not in {
            "absent",
            "absent_partial",
        }:
            raise ValueError("lost_create_absence_unconfirmed")
        now = self.clock()
        detail = json.dumps(
            dict(
                attestation="sha256:" + hashlib.sha256(attestation.encode()).hexdigest(),
                failing_since=row["watch_failing_since"],
                list_read=o["list_read"],
            ),
            sort_keys=True,
        )
        with self.db:
            changed = self.db.execute(
                "UPDATE reservations SET watch_failing_since=NULL,watch_needs_operator=0 "
                "WHERE reservation=? AND watch_needs_operator=1 "
                "AND lost_create_resolution IS NOT NULL AND provider_id IS NULL",
                (row["reservation"],),
            ).rowcount
            if changed != 1:
                raise ValueError("reconcile_not_applicable")
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (
                    row["reservation"],
                    row["operation"],
                    now,
                    "operator_lost_create_watch_cleared",
                    detail,
                ),
            )
        self.next_absence[row["reservation"]] = now + LOST_CREATE_WATCH_INTERVAL_SECONDS

    def _custody_work_started(self, operation):
        """True once custody work proper began: the workload called in, an input was served or
        an output was requested or written. Unlike ``_custody_started`` a run merely seen
        running does not count, so a start-failure loop is still counted after a container was
        caught running on one poll."""
        row = self._row(operation=operation)
        if row["begun"] or row["output"] or row["input_requests"] or row["output_requests"]:
            return True
        return bool(self.inputs is not None and self.inputs.served(operation))

    def _custody_started(self, operation):
        """True once anything beyond the provider placing the instance has happened for the
        operation: a run was seen, the workload began, an input was fetched, an output was
        requested or written, or the service is in recovery. Until then a change of allocation
        is only the provider re-scheduling an instance that never ran."""
        row = self._row(operation=operation)
        if (
            row["begun"]
            or row["output"]
            or row["seen_running"]
            or row["first_running_at"] is not None
            or row["input_requests"]
            or row["output_requests"]
            or row["allocation_uncertain"]
            or row["recovery"]
        ):
            return True
        return bool(self.inputs is not None and self.inputs.served(operation))

    def _provider(self, row, *, health=True):
        row = self._expire_allocation_pending(row)
        try:
            result = self._provider_read(row, health=health)
        except Exception as error:
            if row.get("allocation_pending"):
                # What the read returned while a change is pending (ADR 0226): its error class.
                self._allocation_read(row, "error", error_class=type(error).__name__)
            raise
        current = self._row(row["reservation"])
        flagged = _flagged_identity(current)
        if self.custody_observation_max_age_seconds > 0:
            self._observe_for_custody(current, result, flagged)
        if flagged is not None:
            # A change failed closed (confirmed, expired or a write while unconfirmed): the
            # guardian is always told the changed identity, so it stops with
            # ``allocation_changed`` whatever a later read shows (ADR 0226; review B1).
            return result[0], result[1], flagged[0], flagged[1]
        return result

    def _observe_for_custody(self, row, result, flagged):
        """Lane 7: record a completed provider read (the one writer of ``_observations``). Good
        only for exactly one running instance on the row's bound allocation and machine with no
        change flagged or pending; any other successful read is bad and replaces a good one
        (bad news wins). A failed read never reaches here, so it refreshes nothing."""
        observation, _, allocation, machine = result
        instances = (observation.get("instances") or []) if type(observation) is dict else None
        good = (
            flagged is None
            and type(instances) is list
            and [i.get("state") if type(i) is dict else None for i in instances] == ["running"]
            and bool(row["provider_id"])
            and bool(row["machine"])
            and not row["allocation_uncertain"]
            and not row.get("allocation_pending")
            and allocation == row["allocation"]
            and machine == row["machine"]
        )
        mono = self.monotonic()
        for name in [
            n
            for n, e in self._observations.items()
            if not 0 <= mono - e["mono"] <= MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS
        ]:
            del self._observations[name]
        self._observations[row["reservation"]] = dict(
            good=good,
            provider_id=row["provider_id"],
            allocation=row["allocation"],
            machine=row["machine"],
            wall=self._read_time(),
            # A read made ahead of its turn is as old as it is, on both clocks.
            mono=mono - max(0.0, self.clock() - self._read_time()),
        )

    def _read_time(self):
        """When the provider read being judged began (ADR 0349): now, unless it was made ahead of
        its turn beside a batch's other reads. An older sighting is only ever recorded as old."""
        began = getattr(self, "_read_began", None)
        return self.clock() if began is None else began

    def _custody_cache_hit(self, path, row, status, acknowledging):
        """Lane 7: the exact predicate under which a custody call is answered from the last
        observation instead of a provider read. Called after every pre-check passed and the
        call was charged (token verified for the bound group and machine). Otherwise False, and
        the call reads fresh as before."""
        max_age = self.custody_observation_max_age_seconds
        if max_age <= 0 or path not in PROVIDER_READ_COUNTED_PATHS:
            return False
        entry = self._observations.get(row["reservation"])
        if entry is None:
            return False
        if (
            status["status"] != "armed"
            or acknowledging
            or status["allocation_uncertain"]
            or row["recovery"]
            or row["allocation_uncertain"]
            or not row["begun"]
            or not row["provider_id"]
            or not row["machine"]
            or row.get("allocation_pending")
            or row["budget_fenced"]
            or row["rate_unknown"]
        ):
            return False
        mono_age, wall_age = self.monotonic() - entry["mono"], self.clock() - entry["wall"]
        if (
            not entry["good"]
            or entry["provider_id"] != row["provider_id"]
            or entry["allocation"] != row["allocation"]
            or entry["machine"] != row["machine"]
            or not 0 <= mono_age <= max_age
            or not 0 <= wall_age <= max_age
        ):
            return False
        return (
            self.clock() < self._stop_deadline(row)
            and self.clock() - row["heartbeat"] < WORKLOAD_HEARTBEAT_FRESH_SECONDS
        )

    def _custody_final_read(self, row, mark):
        """Lane 7: a chunk answered from the cache completed the outputs; read the provider
        fresh and apply the fresh path's identity checks before they are recorded complete.
        A transient failure answers 503 (``custody_transient``) with the chunk stored and
        completion unrecorded; another identity, a stopped group or a pending change refuses."""
        self._note_custody("fresh_final")
        try:
            with self._calling("custody_fresh"):
                observation, _, allocation, machine = self._provider(row)
        except (ValueError, TimeoutError) as error:
            if is_transient_read_failure(error):
                mark["read_failure"] = True
                self._note_workload_read_failure(row)
                error.custody_transient = True
            raise
        row = self._row(row["reservation"])
        instances = observation.get("instances") or []
        if (
            [i.get("state") for i in instances] != ["running"]
            or not row["machine"]
            or row["allocation_uncertain"]
            or allocation != row["allocation"]
            or machine != row["machine"]
            or self.clock() >= self._stop_deadline(row)
            or self.clock() - row["heartbeat"] >= WORKLOAD_HEARTBEAT_FRESH_SECONDS
        ):
            raise ValueError("workload_rejected")
        if row.get("allocation_pending"):
            self._flag_write_while_unconfirmed(row)
            raise ValueError("workload_rejected")

    # -- ADR 0226: an allocation change is acted on only once confirmed ------------------
    #
    # ``allocation_pending`` (JSON) while a change is unconfirmed:
    #   since            first unconfirmed sighting: the bound clock, never restarted by a new
    #                    candidate or a revert that has not held (review B3)
    #   allocation/machine  the current candidate, or None after the bound identity read again
    #   cand_first_at    when the current candidate was first read (the confirmation gap)
    #   last_allocation/last_machine  the last candidate read (reported once failed closed)
    #   reverted_at      when the bound identity was read again with no candidate since
    #   flagged          the basis once failed closed; never cleared by a later read (B1)

    @staticmethod
    def _identity_digest(value):
        """A short digest of a provider identity (never stored raw)."""
        if value is None:
            return None
        return hashlib.sha256(str(value).encode()).hexdigest()[:12]

    @staticmethod
    def _pending(row):
        try:
            found = json.loads(row.get("allocation_pending") or "null")
        except (ValueError, TypeError):
            return {"since": float("-inf")}  # unreadable: the bound has passed (fail closed)
        return found if type(found) is dict else None

    def _store_pending(self, row, record, note=None):
        with self.db:
            self.db.execute(
                "UPDATE reservations SET allocation_pending=? WHERE reservation=?",
                (
                    None if record is None else json.dumps(record, sort_keys=True),
                    row["reservation"],
                ),
            )
            if note is not None:
                self._allocation_change_note(row, note)

    def _allocation_read(
        self, row, result, *, allocation=None, machine=None, error_class=None, shape=None
    ):
        """One event per read made while a change is pending: what the read returned (the
        bound identity, a differing one as digests, an empty list, or the error class), with
        the instance's state, version and the instance count when it returned one. A bound
        read clears an unflagged pending change only once it has held for a confirmation gap
        (a revert that has not held keeps the bound clock running); it never clears a change
        that failed closed."""
        if not row.get("allocation_pending") and result != "differs":
            return
        detail = {"result": result, **(shape or {})}
        if allocation is not None:
            detail["instance"] = self._identity_digest(allocation.split(":")[0])
            detail["machine"] = self._identity_digest(machine)
        if error_class is not None:
            detail["error_class"] = str(error_class)[:80]
        with self.db:
            self.db.execute(
                "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                (
                    row["reservation"],
                    row["operation"],
                    self.clock(),
                    ALLOCATION_READ_KIND,
                    json.dumps(detail, sort_keys=True, separators=(",", ":")),
                ),
            )
        if result != "bound" or not row.get("allocation_pending"):
            return
        pending = self._pending(row)
        if pending is None or pending.get("flagged") or row.get("allocation_uncertain"):
            return  # a failed-closed change is never undone by a later read (review B1)
        now = self._read_time()
        if pending.get("allocation") is not None:
            # The bound identity again: the candidate is dropped, the bound clock keeps running.
            self._store_pending(
                row, dict(pending, allocation=None, machine=None, reverted_at=now), "reverting"
            )
        elif now - float(pending.get("reverted_at", now)) >= ALLOCATION_CONFIRM_GAP_SECONDS:
            # The bound identity has held for a confirmation gap: not a move.
            self._store_pending(row, None, "reverted")

    def _allocation_change_note(self, row, outcome):
        self._frame_note(row["reservation"], ALLOCATION_CHANGE_KIND, {"outcome": outcome})

    def _allocation_change_confirmed(self, row, allocation, machine, shape=None):
        """True when this read confirms a pending change to exactly this identity (a second
        successful fresh read, ``ALLOCATION_CONFIRM_GAP_SECONDS`` or more after this candidate
        was first read); otherwise records this read as the pending change and returns False.
        The bound clock (``since``) starts at the first unconfirmed sighting and never restarts
        while a change is pending."""
        now = self._read_time()  # the gap is between the reads, not between their judgements
        pending = self._pending(row)
        self._allocation_read(row, "differs", allocation=allocation, machine=machine, shape=shape)
        same = (
            pending is not None
            and pending.get("allocation") == allocation
            and pending.get("machine") == machine
        )
        if (
            same
            and now - float(pending.get("cand_first_at", now)) >= ALLOCATION_CONFIRM_GAP_SECONDS
        ):
            return True
        base = pending if pending is not None else {"since": now}
        record = dict(
            base,
            allocation=allocation,
            machine=machine,
            last_allocation=allocation,
            last_machine=machine,
            last_at=now,
            reads=int(base.get("reads", 0)) + 1,
            cand_first_at=base.get("cand_first_at", now) if same else now,
            reverted_at=None,
        )
        self._store_pending(row, record, None if same else "unconfirmed")
        return False

    def _change_basis(self, operation):
        """ADR 0226: the basis of a flagged change, for the guardian's ``allocation_changed``
        detail; None when the frame reports none."""
        row = self._row(operation=operation)
        if not row["allocation_uncertain"]:
            return None
        pending = self._pending(row)
        if pending is not None and pending.get("flagged") in CHANGE_BASES:
            return pending["flagged"]
        return ALLOCATION_BASIS_CONFIRMED

    def _flag_allocation_change(self, row, basis, allocation=None, machine=None):
        """The existing fail-closed path for a changed identity: allocation uncertain, stop-only
        recovery and custody writers closed, with the basis on the frame record. The changed
        identity is kept with the basis (``flagged``), so every later read reports it to the
        guardian, which stops with ``allocation_changed`` (review B1)."""
        pending = self._pending(row) or {"since": self.clock()}
        record = dict(
            pending,
            flagged=basis,
            allocation=allocation or pending.get("allocation") or pending.get("last_allocation"),
            machine=machine or pending.get("machine") or pending.get("last_machine"),
        )
        with self.db:
            self.db.execute(
                "UPDATE reservations SET allocation_uncertain=1,recovery=1,allocation_pending=? "
                "WHERE reservation=?",
                (json.dumps(record, sort_keys=True), row["reservation"]),
            )
            self._allocation_change_note(row, basis)
        self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))

    def _expire_allocation_pending(self, row):
        """A change still unconfirmed ``ALLOCATION_CONFIRM_SECONDS`` after its first sighting
        (failed, empty or partial reads, alternating candidates or a revert that did not hold
        kept it unknown) ends: the existing fail-closed path applies with the read-degradation
        basis. Returns the current row."""
        if not (row.get("allocation_pending") if hasattr(row, "get") else None):
            return row
        pending = self._pending(row)
        if pending is None or pending.get("flagged") or row["allocation_uncertain"]:
            return row
        try:
            since = float(pending["since"])
        except (KeyError, TypeError, ValueError):
            since = float("-inf")  # unreadable: fail closed now
        if self.clock() - since <= ALLOCATION_CONFIRM_SECONDS:
            return row
        self._flag_allocation_change(row, ALLOCATION_BASIS_DEGRADED)
        return self._row(row["reservation"])

    def _write_while_pending(self, row):
        """A bound frame with an unflagged pending change (ADR 0226 item 6)."""
        if not row.get("allocation_pending") or row["allocation_uncertain"]:
            return False
        if not row["machine"] or not row["provider_id"]:
            return False
        pending = self._pending(row)
        return pending is not None and not pending.get("flagged")

    def _flag_write_while_unconfirmed(self, row):
        """Review B2: a write (begin-once or output) while a change is unconfirmed fails the
        change closed at once (basis ``write_while_unconfirmed``), so the frame stops as a
        moved one (``allocation_changed``, retried as a reallocation) rather than leaving the
        workload a refused write on a frame that looks healthy."""
        pending = self._pending(row)
        if pending is None or pending.get("flagged") or row["allocation_uncertain"]:
            return
        self._flag_allocation_change(row, ALLOCATION_BASIS_WRITE)

    def _provider_read(self, row, *, health=True):
        result = self._retrying_read(
            row,
            "provider_read_retries",
            lambda: self._send(
                row, "read_instance" if row["provider_id"] else "read_group", row["provider_id"]
            ),
            failure_kind=PROVIDER_READ_KIND,
            health=health,
        )
        observation = result.observation
        if type(observation) is not dict or not observation.get("provider_id"):
            raise ValueError("provider_unknown")
        group = normalized_uuid(observation["provider_id"])
        if row["provider_id"] and group != row["provider_id"]:
            raise ValueError("provider_identity_changed")
        if not row["provider_id"]:
            # Never bind one provider group to two frames that may still bill: a stop, an
            # accrual or a workload token for one would then act for the other.
            for (other,) in self.db.execute(
                "SELECT reservation FROM reservations WHERE provider_id=? AND reservation!=?",
                (group, row["reservation"]),
            ).fetchall():
                if self._frame_verdict(self._row(other)) not in {"stopped", "reconciled"}:
                    raise ValueError("provider_identity_in_use")
        with self.db:
            self.db.execute(
                "UPDATE reservations SET provider_id=? WHERE reservation=?",
                (group, row["reservation"]),
            )
            self._frame_note(row["reservation"], "bound", {"provider_id": group}, once=True)
        if "instances" not in observation:
            current = self._row(row["reservation"])
            observation = self._retrying_read(
                current,
                "provider_read_retries",
                lambda: self._send(current, "read_instance", group),
                failure_kind=PROVIDER_READ_KIND,
            ).observation
        instances = observation.get("instances")
        if type(instances) is not list or len(instances) > 1:
            raise ValueError("allocation_unknown")
        allocation = row["allocation"] or "unallocated"
        machine = row["machine"]
        if instances and not row["allocation"] and instances[0].get("state") not in STARTED:
            # Salad may try several nodes while an instance is
            # allocating/downloading/creating, then settle on another.
            # Nothing can write before the container runs, so placement is bound
            # only once it is running; any later identity change is still flagged.
            return observation, group, allocation, machine
        if (
            instances
            and row["allocation"]
            and instances[0].get("state") not in STARTED
            and not (instances[0].get("machine_id") and instances[0].get("instance_id"))
            and not self._custody_started(row["operation"])
        ):
            # A replacement the provider has not placed yet, before anything ran: keep the
            # bound placement until it is placed; the guardian's clocks keep running meanwhile.
            return observation, group, row["allocation"], row["machine"]
        if instances:
            instance = instances[0]
            machine = normalized_uuid(instance["machine_id"])
            allocation = normalized_uuid(instance["instance_id"]) + ":" + machine
            if (
                row["allocation"]
                and (allocation != row["allocation"] or machine != row["machine"])
                and not self._custody_started(row["operation"])
                and self.guardian.rebinds_left(row["operation"]) > 0
            ):
                # Re-scheduled before anything ran or any custody began: record the new placement
                # and let the guardian re-bind (it applies the bound on how often). It sees the
                # old allocation as ``prior_allocation_id`` and decides; nothing is flagged here.
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET allocation=?,machine=? WHERE reservation=?",
                        (allocation, machine, row["reservation"]),
                    )
                return observation, group, allocation, machine
            if row["allocation"] and (allocation != row["allocation"] or machine != row["machine"]):
                if row["allocation_uncertain"]:
                    # Already flagged (confirmed, or failed closed): the old path, unchanged.
                    with self.db:
                        self.db.execute(
                            "UPDATE reservations SET allocation_uncertain=1,recovery=1 "
                            "WHERE reservation=?",
                            (row["reservation"],),
                        )
                    self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
                    return observation, group, allocation, machine
                if not self._allocation_change_confirmed(
                    row, allocation, machine, _read_shape(observation)
                ):
                    # ADR 0226: one differing read is not a move. Keep the bound identity (the
                    # guardian sees no change and the workload's calls are still verified
                    # against the bound machine); the change waits for a confirming read.
                    return observation, group, row["allocation"], row["machine"]
                # Return changed identity to guardian, never adopt replacement.
                self._flag_allocation_change(row, ALLOCATION_BASIS_CONFIRMED, allocation, machine)
                return observation, group, allocation, machine
            self._allocation_read(row, "bound", shape=_read_shape(observation))
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET allocation=?,machine=? WHERE reservation=?",
                    (allocation, machine, row["reservation"]),
                )
                if instance.get("state") == "running":
                    # The placement is bound from an instance that is running right now: record
                    # that something ran (the flag only; accrual is still started by the poll),
                    # so a later change of allocation is never taken for a pre-start re-schedule.
                    self.db.execute(
                        "UPDATE reservations SET seen_running=1 WHERE reservation=?",
                        (row["reservation"],),
                    )
        if not instances:
            # Recorded only while a change is pending.
            self._allocation_read(row, "empty", shape=_read_shape(observation))
        return observation, group, allocation, machine

    def _assignment(self, row):
        proposal = RemoteProposal.model_validate_json(row["proposal"])
        p = proposal.selection.salad
        return GuardianAssignment(
            CustodyBinding(**json.loads(row["binding"])),
            p.organization,
            p.project,
            row["provider_id"],
            p.group,
            "unallocated",
            proposal.selection.manifests.image,
            row["deadline"],
            # ADR 0238: the guardian's control-disconnect and missed-poll (2 x poll) clocks cover
            # the admitted pass gap for the configured frame count.
            heartbeat_seconds=self.heartbeat_silence_seconds,
            poll_seconds=self.missed_poll_seconds / 2,
            running_seconds=row["running_seconds"],
        )

    def _observe(self, assignment):
        row = self._row(operation=assignment.binding.operation)
        observation, group, allocation, _ = self._provider(row)
        counts = observation.get("instance_status_counts")
        terminal = (
            observation.get("state") == "stopped"
            and type(counts) is dict
            and set(counts)
            == {"allocating_count", "creating_count", "running_count", "stopping_count"}
            and all(type(v) is int and v == 0 for v in counts.values())
            and observation.get("pending_change") is False
            and not observation.get("instances")
            and observation.get("instance_counts_complete", True) is True
        )
        status = self.guardian.status(assignment.binding.operation)
        stopping = status["reason"] != "armed" or row["recovery"]
        now = self._read_time()
        if _running(observation):
            # Billing may have begun any time after the last poll that did not see
            # the instance running; start accrual there, conservatively.
            # The running cap (seen_running_at) starts only on the instance's own ``running``;
            # accrual still starts at the first group-level read.
            latch = _instance_running(observation)
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET seen_running=1,"
                    "accrual_only=CASE WHEN first_running_at IS NULL AND seen_running_at IS NULL"
                    " AND ?=0 THEN 1 ELSE accrual_only END,"
                    f"{_ACCOUNT_FROM_BACKDATE},"
                    "first_running_at=COALESCE(first_running_at,last_unseen_at,"
                    f"{_NO_UNSEEN_BACKDATE}),"
                    "seen_running_at=COALESCE(seen_running_at,"
                    f"CASE WHEN ?=1 THEN ?-{_CAP_START_SHIFT} END) WHERE reservation=?",
                    # No earlier unseen poll: it may have run up to one poll gap, and no
                    # start can have been sent before the start admission.
                    (
                        int(latch),
                        now - self.admission_gap_seconds,
                        now - self.admission_gap_seconds,
                        now - self.admission_gap_seconds,
                        now - self.admission_gap_seconds,
                        int(latch),
                        now,
                        now,
                        row["reservation"],
                    ),
                )
        elif row["first_running_at"] is None:
            backdated = 0
            if terminal and row["provider_id"]:
                # Stopped without ever being observed running: once a start was admitted it may
                # have run and stopped between two polls. Charge at least one poll gap, but
                # never from before that admission: no start can have been sent earlier.
                # ADR 0292: with no start admitted (``start_admitted_at`` NULL, decided in this
                # statement, not from the row read before the provider read) this is the
                # created, never-started autostart=false group: nothing ran, nothing is charged.
                with self.db:
                    backdated = self.db.execute(
                        "UPDATE reservations SET first_running_at=MAX(start_admitted_at,"
                        "MIN(?, COALESCE(last_unseen_at,?))),"
                        # Accrual is accounted from the same backdated instant, as at the
                        # sibling latch sites (_ACCOUNT_FROM_BACKDATE): passes before this
                        # read already moved accounted_at past it, and a frame that is
                        # already stopping freezes the amount on its next forced account.
                        "accounted_at=MIN(accounted_at,MAX(start_admitted_at,"
                        "MIN(?, COALESCE(last_unseen_at,?)))) WHERE reservation=? "
                        "AND first_running_at IS NULL AND start_admitted_at IS NOT NULL",
                        (
                            now - self.admission_gap_seconds,
                            now,
                            now - self.admission_gap_seconds,
                            now,
                            row["reservation"],
                        ),
                    ).rowcount
            if backdated:
                pass
            elif _positively_not_running(observation):
                # Only positive evidence that nothing runs yet may advance this;
                # an empty or ambiguous read must never shrink the backdated window.
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET last_unseen_at=? WHERE reservation=? "
                        "AND first_running_at IS NULL",
                        (now, row["reservation"]),
                    )
        state = (
            "stopped"
            if terminal and (row["begun"] or row["seen_running"] or stopping)
            else "pending"
        )
        if _running(observation):
            # The guardian starts its running cap on ``running``: a group-level read over a
            # still-pulling instance is reported pending (accrual above already started).
            state = "running" if _instance_running(observation) else "pending"
        if row["allocation_uncertain"]:
            state = "unknown"
        return ProviderObservation(
            assignment.organization,
            assignment.provider_project,
            group,
            assignment.group_name,
            allocation,
            assignment.image_digest,
            state,
            self._read_time(),
            prior_allocation_id=row["allocation"],
            instance_count=_instance_count(observation),
            group_started=_group_started(observation),
            machine_ids=_machine_ids(observation),
            change_basis=self._change_basis(assignment.binding.operation),
        )

    def _stop(self, assignment):
        row = self._row(operation=assignment.binding.operation)
        if row["provider_id"] != assignment.group_id:
            raise ValueError("stop_identity_mismatch")
        return self._send(row, "stop", assignment.group_id).status

    @staticmethod
    def _request(argv):
        if len(argv) != 10 or argv[:2] != ["v1", "public-integers-v1"]:
            raise ValueError("unsupported_workload")
        fields = (
            "version",
            "public_input",
            "operation",
            "epoch",
            "destination",
            "watchdog",
            "max_seconds",
            "max_output_bytes",
            "max_output_files",
            "dimension",
        )
        values = [*argv[:6], *map(int, argv[6:])]
        request = dict(zip(fields, values, strict=True))
        if not (
            1 <= request["max_seconds"] <= 300
            and 256 <= request["max_output_bytes"] <= 65536
            and request["max_output_files"] == 1
            and 2 <= request["dimension"] <= 32
        ):
            raise ValueError("unsupported_workload")
        return request

    @classmethod
    def _request_for(cls, proposal):
        """Dispatch to the reviewed binding; smoke keeps parsing its exact argv."""
        execution = proposal.selection.salad.execution
        if execution.argv_binding != "workload_v1":
            return cls._request(execution.argv)
        work = execution.workload
        if not work.outputs_supported():
            raise ValueError("outputs_unsupported")
        if work.workload_seconds > proposal.selection.resources.max_seconds:
            raise ValueError("unsupported_workload")
        return dict(
            operation=proposal.operation_id,
            epoch=str(proposal.epoch),
            destination=work.custody_host,
            watchdog=execution.watchdog_profile,
            max_seconds=work.workload_seconds,
            max_output_bytes=work.output_bytes,
            max_output_files=len(work.outputs),
        )

    @staticmethod
    def _declared_outputs(proposal):
        """workload_v1 declared outputs (name, max_bytes); None for the fixed smoke."""
        execution = proposal.selection.salad.execution
        if execution.argv_binding != "workload_v1":
            return None
        return execution.workload.output_plan()

    @staticmethod
    def _running_window(execution, request, remaining):
        """Billed running window: workload runtime (+ upload grace for workload_v1)."""
        return running_window_seconds(execution.argv_binding, request["max_seconds"], remaining)

    def admin(self, body, accepted_at=None):
        """Administrator request. ``accepted_at`` is the service clock when the
        listener accepted the connection (unix socket or HTTPS), before the frame or
        body read; direct callers default to now.

        Loop freshness is judged at acceptance, as for workload requests: the loop
        and admin handling share one thread, so bounded provider reads made while
        handling this request (a heartbeat's rate refresh) delay the next loop pass
        but cannot make a stale loop look fresh. Expiry and deadlines are judged now.
        """
        accepted = self.clock() if accepted_at is None else accepted_at
        action, reservation = body["operation"], body["reservation"]
        fields = {"operation", "reservation"}
        if action == "reserve":
            fields |= {
                "route_id",
                "org_id",
                "project_id",
                "proposal",
                "routing_package",
                "runtime_package",
                "budget_binding",
                "route_digest",
                "deadline",
            }
        elif action == "bind":
            fields |= {"provider_id", "allocation_id"}
        elif action == "reconcile":
            fields |= {"attestation"}
        elif action == "input_ticket":
            fields |= {"input_ticket"}
        elif action == "import_chunk":
            fields |= {"name", "seq"}
        elif action == "create_rejected":
            fields |= {"rejection"}
        elif action == "release_unclaimed":
            fields |= {"proof"}
        if action == "reserve" and "data_class_sealed" in body:
            # Optional so an older trusted server still reserves (as not sealed); when sent it
            # must be an exact boolean.
            if type(body["data_class_sealed"]) is not bool:
                raise ValueError("invalid_admin_request")
            fields |= {"data_class_sealed"}
        if set(body) != fields:
            raise ValueError("invalid_admin_request")
        if action == "open_frames":
            # Read-only capacity answer (the executor asks before it commits an attempt, so a
            # full open-frame fence defers the launch instead of failing a reserve). Counted
            # exactly as the reserve counts (``_open_frames``, never-bound frames included),
            # without accounting writes; ``reservation`` is the asking route's own digest and
            # is excluded only if a frame for it already exists. Nothing is reserved or changed.
            if type(reservation) is not str or not re.fullmatch(r"[0-9a-f]{64}", reservation):
                raise ValueError("invalid_admin_request")
            own = self.db.execute(
                "SELECT operation FROM reservations WHERE reservation=?", (reservation,)
            ).fetchone()
            return dict(
                reservation=reservation,
                open_billable_frames=len(self._open_frames(own[0] if own else "", account=False)),
                max_open_billable_frames=self.max_open_billable_frames,
                observed_at=self.loop_at,
                provider_reads=self.provider_reads(),
                # v0.150.0: a few integers counting this guardian's own Salad requests.
                salad_calls=self.call_stats.summary(self.clock()),
                # ADR 0305: only with a tunables file, so a config without one answers as before.
                **(
                    {} if self.tunables_report is None else {"tunables": dict(self.tunables_report)}
                ),
            )
        if action == "holds":
            # Read-only ownership answer for control's reader of several guardians: whether
            # this guardian's own custody database holds ``reservation``, and this guardian's
            # label. Local rows only: no provider call, no write, no loop-freshness gate (it
            # changes nothing and is never a verdict).
            if type(reservation) is not str or not re.fullmatch(r"[0-9a-f]{64}", reservation):
                raise ValueError("invalid_admin_request")
            held = self.db.execute(
                "SELECT 1 FROM reservations WHERE reservation=?", (reservation,)
            ).fetchone()
            return dict(
                reservation=reservation, held=held is not None, group_label=self.group_label
            )
        if action == "group_state":
            # Read-only provider read of the frame's group for an operator (provider GETs
            # only; no write, no frame fence, no verdict): ``salad_group_state``.
            from .salad_group_state import group_state

            return group_state(self, reservation)
        now = self.clock()
        if action == "reserve":
            from .experiment_budget_models import SaladBudgetBinding

            budget = SaladBudgetBinding.model_validate(body["budget_binding"])
            p = RemoteProposal.model_validate(body["proposal"])
            package = RemoteExecutionPackage.model_validate(body["routing_package"])
            if (
                package.proposal != p
                or package.org_id != body["org_id"]
                or package.project_id != body["project_id"]
                or type(body["deadline"]) not in {int, float}
                or not math.isfinite(body["deadline"])
            ):
                raise ValueError("reservation_mismatch")
            profile = p.selection.salad
            if (
                not profile
                or not profile.execution
                or profile.organization not in self.organization_ids
            ):
                raise ValueError("provider_scope_unenrolled")
            if profile.execution.argv_binding == "workload_v1":
                # Refuse before any other work: custody cannot hold these outputs.
                self._request_for(p)
            runtime = body["runtime_package"]
            if (
                budget.admitted_attempt_id != p.attempt_id
                or budget.operation_id != p.operation_id
                or budget.lease_id != p.lease_id
                or budget.epoch != p.epoch
                or budget.package_digest != p.package_digest
                or budget.max_exposure_cents < profile.execution.max_cost_cents
                or budget.expires_at.timestamp() < body["deadline"]
                or budget.reservation_digest
                != canonical_digest(
                    [
                        budget.experiment_id,
                        budget.admitted_attempt_id,
                        budget.grant_id,
                        budget.authorization_revision,
                        budget.max_exposure_cents,
                    ]
                )
            ):
                raise ValueError("budget_binding_mismatch")
            budget_json = budget.model_dump_json()
            if (
                type(runtime) is not dict
                or canonical_digest(runtime) != p.package_digest
                or runtime["operation_id"] != p.operation_id
                or runtime["epoch"] != p.epoch
                or runtime["lease_id"] != p.lease_id
                or runtime["project_id"] != package.project_id
                or runtime["task_id"] != package.task_id
                or runtime.get("org_id", package.org_id) != package.org_id
                or runtime["plan_digest"] != p.plan_digest
                or canonical_digest(runtime["plan"]) != p.plan_digest
                or runtime["pinned_image"] != p.selection.manifests.image
                or runtime["snapshot_digest"] != p.selection.manifests.data
                or body["deadline"] > _parse_utc(runtime["hard_expires_at"]).timestamp()
            ):
                raise ValueError("runtime_package_mismatch")
            plan = runtime["plan"]
            spec = ExecutionSpec.model_validate(plan["execution_spec"])
            argv = derived_salad_argv(
                profile.execution.model_dump(mode="json"),
                spec.argv,
                p.operation_id,
                p.epoch,
                p.selection.resources.max_seconds,
            )
            declared = self._declared_outputs(p)
            if (
                argv != profile.execution.argv
                or profile.execution.max_output_bytes > spec.max_output_bytes
                or spec.output_paths
                != ([LEGACY_OUTPUT_NAME] if declared is None else [o["name"] for o in declared])
                or profile.execution.max_output_files != len(spec.output_paths)
                or spec.input_snapshot_digest != runtime["snapshot_digest"]
                or profile.execution.max_cost_cents > plan["budget_cents"]
                or p.selection.resources.max_seconds
                > route_window_limit(p.selection.target, plan["max_duration_seconds"])
            ):
                raise ValueError("approved_spec_mismatch")
            request = self._request_for(p)
            if (
                request["operation"] != p.operation_id
                or request["epoch"] != str(p.epoch)
                or request["destination"] != self.destination
                or request["watchdog"] != profile.execution.watchdog_profile
                or request["max_seconds"] > p.selection.resources.max_seconds
                or request["max_output_bytes"] > profile.execution.max_output_bytes
                or request["max_output_files"] > profile.execution.max_output_files
                or reservation != canonical_digest([body["route_id"], body["route_digest"]])
                or body["route_digest"] != canonical_digest(package.model_dump(mode="json"))
                # The guardian's outer stop covers the approved route window
                # (allocation + image pull + workload), not only the workload's
                # own runtime argument, which is already bounded by that window.
                or not now < body["deadline"] <= now + p.selection.resources.max_seconds
            ):
                raise ValueError("reservation_mismatch")
            binding = CustodyBinding(
                body["org_id"],
                body["project_id"],
                p.operation_id,
                p.epoch,
                profile.execution.artifact_destination,
            )
            serialized = p.model_dump_json()
            self._require_stop_coverage(body["deadline"])
            if not self.db.execute(
                "SELECT 1 FROM reservations WHERE reservation=?", (reservation,)
            ).fetchone():
                # A first reserve this service cannot admit yet leaves no frame behind (it would
                # count as open and refuse every other route). A repeated one goes on to record
                # its heartbeat and is refused below, as before.
                self._require_fresh_loop(accepted)
                self._require_fresh_verifier()
            try:
                rate, rate_at = self._rate({"proposal": serialized})
            except ValueError as error:
                raise reserve_rate_refusal(error) from None
            # Only billed (running) time is charged: the window is the workload's
            # own runtime argument, never longer than the route window.
            running = self._running_window(profile.execution, request, body["deadline"] - now)
            # Billed time can exceed the running window by up to one unseen poll gap.
            # With more than one frame allowed, a pass may read every open frame (see
            # unseen_run_gap_seconds), so the gap charged here is the configured one; above
            # four frames it is the per-frame tick interval (admission_gap_seconds).
            # The live check's pre-create cost check charges this same bound (ADR 0291).
            billed = admission_billed_bound_seconds(
                profile.execution.argv_binding,
                request["max_seconds"],
                body["deadline"] - now,
                self.max_open_billable_frames,
            )
            if billed_bound_cents(rate, billed) > profile.execution.max_cost_cents:
                raise ValueError("budget_insufficient")
            # Accounting writes (it commits), so bring every frame up to date before the
            # transaction; the checks inside it only read.
            self._open_billable_frames(p.operation_id)
            if self.total_cap_cents is not None:
                self._committed(exclude=reservation)
            fenced_at = fenced_rows = None
            try:
                with self.db:
                    # The total-cap check, the open-frame count and the insert are one write
                    # transaction: the aggregate of every other frame's hold is read under the
                    # same lock that adds this frame's.
                    self.db.execute("BEGIN IMMEDIATE")
                    if self.total_cap_cents is not None and (
                        self._committed(exclude=reservation, account=False)
                        + Decimal(profile.execution.max_cost_cents)
                        > self.total_cap_cents
                    ):
                        raise ValueError("total_budget_exhausted")
                    open_rows = self._open_frames(p.operation_id, account=False)
                    if len(open_rows) >= self.max_open_billable_frames:
                        fenced_at, fenced_rows = len(open_rows), open_rows
                        raise ValueError("single_operation_orphan_exposure")
                    if any(self._same_provider_group(o, profile) for o in open_rows):
                        # Only reachable with more than one frame allowed.
                        raise ValueError("provider_group_in_use")
                    self.db.execute(
                        "INSERT OR IGNORE INTO reservations(reservation,operation,tenant,project,"
                        "proposal,binding,deadline,heartbeat,routing_package,route_id,runtime_package,"
                        "budget_binding,running_seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            reservation,
                            p.operation_id,
                            body["org_id"],
                            body["project_id"],
                            serialized,
                            binding.key(),
                            body["deadline"],
                            now,
                            package.model_dump_json(),
                            body["route_id"],
                            encoded(runtime).decode(),
                            budget_json,
                            running,
                        ),
                    )
                    self._frame_note(reservation, "reserved", once=True)
                    row = self._row(reservation)
                    if (
                        row["proposal"] != serialized
                        or row["binding"] != binding.key()
                        or row["routing_package"] != package.model_dump_json()
                        or row["route_id"] != body["route_id"]
                        or row["runtime_package"] != encoded(runtime).decode()
                        or row["budget_binding"] != budget_json
                        or body["deadline"] < row["deadline"]
                    ):
                        raise ValueError("reservation_mismatch")
                    if body.get("data_class_sealed") is True:
                        # Sealed on any reserve stays sealed (a partition sealed between two
                        # reserves still seals the run); a later reserve never unseals it.
                        self.db.execute(
                            "UPDATE reservations SET data_class_sealed=1 WHERE reservation=?",
                            (reservation,),
                        )
                    # A repeated reserve before any create admission is the trusted server's
                    # own pre-create retry (ADR 0205): it counts as a heartbeat, so the retry
                    # spacing cannot push the frame into recovery. Never after "ready", a
                    # binding or recovery: those keep the ordinary silence bound.
                    self.db.execute(
                        "UPDATE reservations SET heartbeat=? WHERE reservation=? "
                        "AND last_ready_at IS NULL AND recovery=0 AND provider_id IS NULL "
                        "AND heartbeat<=?",
                        (now, reservation, now),
                    )
                    if row["accounted_at"] is None:
                        self.db.execute(
                            "UPDATE reservations SET rate=?,rate_at=?,accounted_at=?,cost_cap=?,"
                            "rate_unknown=0 WHERE reservation=?",
                            (
                                format(rate, "f"),
                                rate_at,
                                now,
                                profile.execution.max_cost_cents,
                                reservation,
                            ),
                        )
            except ValueError:
                if fenced_at is not None:
                    # Receipted after the rollback; the total-cap refusal, checked first, is
                    # not a fence refusal. The blockers are the rows that were counted.
                    try:
                        blockers = self._blocking_frames(p.operation_id, fenced_rows)
                    except Exception:
                        blockers = None  # the count alone is still recorded
                    self._record_fence_refusal(reservation, p.operation_id, fenced_at, blockers)
                raise
            # Aggregate operation cap is allocated once. The fixed smoke keeps one
            # undeclared bounded output; workload_v1 binds every declared output
            # name and per-file cap (ADR 0036 phase 3). No checkpoint destinations.
            self.custody.register(
                binding,
                byte_cap=request["max_output_bytes"],
                file_cap=request["max_output_files"],
                expected_files=1 if declared is None else len(declared),
                outputs=declared,
            )
        # Any admin call on a frame puts it back on every pass until the loop has judged it again.
        self._idle_never_bound.pop(reservation, None)
        row = self._row(reservation)
        if action == "input_ticket" and body["input_ticket"] is None:
            # Dropping is always allowed: no readiness, budget or stop_only check may keep a
            # held ticket alive.
            if self.inputs is None:
                raise ValueError("input_unconfigured")
            self.inputs.drop(row["operation"])
            return dict(reservation=reservation, state="ready", observed_at=self.loop_at)
        if action in {"bind", "ready", "heartbeat", "input_ticket"}:
            from .experiment_budget_models import SaladBudgetBinding

            budget = SaladBudgetBinding.model_validate_json(row["budget_binding"] or "{}")
            if budget.expires_at.timestamp() <= now:
                raise ValueError("budget_binding_expired")
            self._require_stop_coverage(row["deadline"])
        if action == "bind":
            self._budget(row, refresh=True, fence_transient=False)
            # Caller-supplied allocation/group is not evidence. Independently
            # reconcile the exact approved selection through authenticated API.
            with self._calling("bind"):
                _, group, _, _ = self._provider(row)
            if normalized_uuid(body["provider_id"]) != group:
                raise ValueError("provider_identity_mismatch")
            row = self._row(reservation)
            self.guardian.arm(self._assignment(row))
        elif action in {"heartbeat", "ready"}:
            if row["recovery"] or now >= self._stop_deadline(row):
                raise ValueError("stop_only")
            # A bound route's heartbeat keeps the ADR 0204/0332 tolerance; ready stays strict.
            self._budget(
                row,
                refresh=True,
                tolerate=action == "heartbeat",
                fence_transient=action == "heartbeat" and bool(row["provider_id"]),
            )
            if action == "heartbeat":
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET heartbeat=? WHERE reservation=?",
                        (now, reservation),
                    )
                if row["provider_id"]:
                    self.guardian.heartbeat(row["operation"])
        elif action == "input_ticket":
            # From the authenticated trusted server only; the workload cannot reach this.
            if self.inputs is None:
                raise ValueError("input_unconfigured")
            if row["recovery"] or now >= self._stop_deadline(row):
                raise ValueError("stop_only")
            proposal = RemoteProposal.model_validate_json(row["proposal"])
            max_bytes = proposal.selection.resources.disk_mb * 1024 * 1024
            execution = proposal.selection.salad.execution
            if execution is not None and execution.argv_binding == "workload_v1":
                # A generic workload receives input only when its reviewed contract
                # declares one (bound to manifests.data by the selection model).
                declared = execution.workload.input
                if declared is None:
                    raise ValueError("input_not_declared")
                max_bytes = min(max_bytes, declared.max_bytes)
            # Installed only after the readiness checks below: a refused call holds nothing.
            install = dict(
                operation=row["operation"],
                ticket=body["input_ticket"],
                expected_digest=proposal.selection.manifests.data,
                max_bytes=max_bytes,
                # Re-read on every fetch: the stop deadline shrinks once the job runs.
                deadline=lambda: self._stop_deadline(self._row(reservation)),
            )
        elif action == "cancel":
            if self.inputs:
                self.inputs.drop(row["operation"])
            with self.db:
                self._first_recovery_cause(reservation, "control_cancel")
                self.db.execute(
                    "UPDATE reservations SET recovery=1 WHERE reservation=?", (reservation,)
                )
            self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
            if row["provider_id"]:
                self._cancel(row["operation"])
        elif action == "status":
            return self._status(row)
        elif action == "create_rejected":
            # Like cancel, only fences: never gated on loop or budget readiness.
            return self._create_rejected(row, body["rejection"])
        elif action == "release_unclaimed":
            # Like create_rejected: fences at once; a release needs this service's own reads.
            return self._release_unclaimed(row, body["proof"])
        elif action == "close_frame":
            # Like cancel: stop-only, never gated on loop or verifier readiness.
            return self._close_frame(row)
        elif action == "import":
            # A cancelled/unknown guardian is not a terminal provider readback.
            # Sealing here would otherwise close writers and expose retained bytes
            # while the GPU could still be running (or its allocation uncertain).
            self._refuse_bind_pending(row)
            if (
                not row["provider_id"]
                or self.guardian.status(row["operation"])["status"] != "stopped"
            ):
                raise ValueError("writers_not_stopped")
            binding = CustodyBinding(**json.loads(row["binding"]))
            manifest = self.custody.seal_operation(binding)
            if not self.custody.uploaded_chunked(binding) and (
                self.custody.retained_outputs(binding) is None
                or [f["name"] for f in manifest["inventories"][0]["files"]] == [LEGACY_OUTPUT_NAME]
            ):
                # Original single-object reply: the fixed smoke, or a single
                # output.json retained through the original endpoint.
                return dict(
                    manifest=manifest,
                    output=strict_json(self.custody.read_retained(binding, LEGACY_OUTPUT_NAME)),
                )
            # Chunked import: the manifest lists per-file sha256 and bytes; the
            # importer pulls each file with import_chunk and verifies it.
            return dict(manifest=manifest, chunk_bytes=OUTPUT_CHUNK_BYTES)
        elif action == "import_chunk":
            self._refuse_bind_pending(row)
            if (
                not row["provider_id"]
                or self.guardian.status(row["operation"])["status"] != "stopped"
            ):
                raise ValueError("writers_not_stopped")
            binding = CustodyBinding(**json.loads(row["binding"]))
            # Sealing is idempotent; it closes writers before any byte is served.
            self.custody.seal_operation(binding)
            if type(body["name"]) is not str or type(body["seq"]) is not int:
                raise ValueError("invalid_admin_request")
            return self.custody.read_chunk(binding, body["name"], body["seq"])
        elif action == "reconcile":
            return self._reconcile(row, body["attestation"])
        elif action not in {"reserve", "bind", "delete_settled_group"}:
            raise ValueError("unsupported_operation")
        finished = self._require_fresh_loop(accepted)
        if finished - accepted > ADMIN_ACCEPT_WINDOW_SECONDS:
            # Normally unreachable: the request alarm fires first.
            raise ValueError("admin_deadline_exceeded")
        if action == "delete_settled_group":
            # A provider effect: only on a fresh loop (checked above), never on the verifier.
            return self._delete_settled_group(row)
        self._require_fresh_verifier()
        # Verify durable custody closure and readable manifest state, not config flags.
        if action in {"reserve", "ready", "bind", "heartbeat", "input_ticket"}:
            inventory = self.custody.db.execute(
                "SELECT closed FROM inventories WHERE binding=?", (row["binding"],)
            ).fetchone()
            if not inventory or inventory[0] or row["recovery"]:
                raise ValueError("custody_unready")
            if row["provider_id"] and not self.guardian.assigned(row["operation"]):
                # ADR 0333: recorded but not yet armed (``bind_pending``). A bind re-reads the
                # group and arms it; a heartbeat is recorded on the reservation (the loop's
                # silence clock) and the guardian's own beat starts when it arms. Anything that
                # admits an effect or delivers input waits for the armed guardian.
                if action not in {"bind", "heartbeat"}:
                    raise ValueError("guardian_unready")
            elif row["provider_id"]:
                state = self.guardian.status(row["operation"])
                if state["status"] != "armed" or state["allocation_uncertain"]:
                    raise ValueError("guardian_unready")
        if action == "input_ticket":
            # Persisted before the ticket is held (ADR 0242): a restart never resumes a frame
            # whose ticket or input budgets only this process knew.
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET input_ticket_installed=1 WHERE reservation=?",
                    (reservation,),
                )
            self.inputs.install(
                install["operation"],
                install["ticket"],
                expected_digest=install["expected_digest"],
                max_bytes=install["max_bytes"],
                deadline=install["deadline"],
            )
        if action == "ready":
            # A create may follow this admission; a rejection report must come after it.
            admitted = self.clock()
            with self.db:
                # ADR 0292: a "ready" on a bound frame is the admission a start may follow
                # (the trusted server asks before every start); the first one is kept. Decided
                # on the stored binding, in the transaction that records the admission.
                self.db.execute(
                    "UPDATE reservations SET last_ready_at=?,start_admitted_at=CASE WHEN "
                    "provider_id IS NOT NULL THEN COALESCE(start_admitted_at,?) "
                    "ELSE start_admitted_at END WHERE reservation=?",
                    (admitted, admitted, reservation),
                )
                self._frame_note(reservation, "ready", {"create_admitted_at": admitted})
        return dict(reservation=reservation, state="ready", observed_at=self.loop_at)

    def loop(self):
        """One guardian pass; retries of each provider-read kind share one window in it."""
        self.retry_windows = {}
        try:
            self._loop_pass()
            self.db_busy_streak = 0
            self._journal_pending_busy()
        except sqlite3.OperationalError as error:
            if not is_db_busy(error):
                raise
            self._loop_db_busy(error)
        finally:
            self.retry_windows = None
            # Outside a pass nothing is shared: an admin read (an operator reconcile) reads fresh.
            self._pass_lists = None
            self._pass_started = None

    def _journal_pending_busy(self):
        """Write the busy passes not yet journaled (the database itself was what was busy, so
        the write waits for a pass that completes). Closed reason and class name only."""
        while self.busy_unjournaled:
            at, name = self.busy_unjournaled[0]
            try:
                with self.db:
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,?,?)",
                        (None, None, at, DB_BUSY_REASON, name),
                    )
            except sqlite3.Error:
                self.diagnostic_write_failures += 1
                del self.busy_unjournaled[:-DB_BUSY_PASS_LIMIT]  # bounded memory
                return
            self.busy_unjournaled.pop(0)

    def _loop_db_busy(self, error):
        """A busy/locked service database in one pass: journal a closed reason, read unready,
        back off. Admission stays fail closed (``guardian_loop_unready``) until a pass
        completes. Only the error's class name is recorded, never its text. A lock that
        outlasts DB_BUSY_PASS_LIMIT consecutive passes raises, so the process exits visibly."""
        self.loop_at = None
        self.db_busy_streak += 1
        name = type(error).__name__
        print(
            json.dumps(
                dict(
                    service="salad-guardian",
                    state="degraded",
                    reason=DB_BUSY_REASON,
                    error_type=name,
                    streak=self.db_busy_streak,
                )
            ),
            file=sys.stderr,
            flush=True,
        )
        self.busy_unjournaled.append((self.clock(), name))
        self._journal_pending_busy()
        if self.db_busy_streak >= DB_BUSY_PASS_LIMIT:
            raise GuardianDbBusyLimit(DB_BUSY_REASON) from None
        self.busy_sleep(
            min(DB_BUSY_BACKOFF_SECONDS * self.db_busy_streak, DB_BUSY_BACKOFF_MAX_SECONDS)
        )

    def _absence_pass_open(self):
        """True while this pass may still start an absence or watch read (ADR 0228): always
        outside a pass, else until ABSENCE_PASS_BUDGET_SECONDS after the pass began."""
        started = self._pass_started
        return started is None or 0 <= self.clock() - started < ABSENCE_PASS_BUDGET_SECONDS

    def _absence_read_slot(self):
        """True (and spent) while this pass may still make a lost-create absence read."""
        if self._absence_reads_left <= 0 or not self._absence_pass_open():
            return False
        self._absence_reads_left -= 1
        return True

    def _shares_list(self, row):
        """True when the transport offers the pass-shared list read and the exact-name read
        (ADR 0228). A transport without them keeps the per-frame ``read_absence``."""
        transport = self.transport_factory(
            RemoteProposal.model_validate_json(row["proposal"]).selection
        )
        return callable(getattr(transport, "list_groups", None)) and callable(
            getattr(transport, "read_name", None)
        )

    def _shared_list(self, row):
        """The project's group list for ``row``: one read per pass and project, shared by every
        frame of the pass (ADR 0228). Returns ``{"list_read", "names"}`` where ``list_read`` is
        "complete" (proves a name absent), "partial" (100+ groups or a pagination key: never
        absence), "unavailable" (the read failed: never absence, never presence) or "deferred"
        (the pass's absence budget is spent: no read was made). Outside a pass it reads fresh."""
        p = RemoteProposal.model_validate_json(row["proposal"]).selection.salad
        key = (p.organization, p.project)
        cache = self._pass_lists
        if cache is not None and key in cache:
            return cache[key]
        if not self._absence_pass_open():
            return dict(list_read="deferred", names=frozenset())
        listing = dict(list_read="unavailable", names=frozenset())
        self.list_reads += 1
        try:
            result = self._send(row, "list_groups")
            o = result.observation
            if (
                result.status == "observed"
                and type(o) is dict
                and o.get("list_read") in {"complete", "partial"}
                and type(o.get("names")) is list
                and all(type(n) is str for n in o["names"])
            ):
                listing = dict(list_read=o["list_read"], names=frozenset(o["names"]))
        except Exception:
            pass  # unavailable: proves neither absence nor presence
        if cache is not None:
            cache[key] = listing
        return listing

    def _listed_absent(self, row):
        """True only when this pass already holds a complete shared list for ``row``'s project
        without its reserved name (no new read is made here)."""
        cache = self._pass_lists
        if not cache:
            return False
        p = RemoteProposal.model_validate_json(row["proposal"]).selection.salad
        listing = cache.get((p.organization, p.project))
        return (
            bool(listing) and listing["list_read"] == "complete" and p.group not in listing["names"]
        )

    def _absence_observation(self, row):
        """The exact-name and project-list evidence for ``row``'s reserved name, in the shape
        ``read_absence`` returns (``group_not_found``, ``list_read`` in absent, absent_partial,
        present or unavailable). The exact read is this frame's own; the list read is the pass's
        shared one (ADR 0228). Any failure of the exact read raises; nothing here is absence."""
        if not self._shares_list(row):
            result = self._send(row, "read_absence")
            if result.status != "observed" or type(result.observation) is not dict:
                raise ValueError("lost_create_absence_unconfirmed")
            return result.observation
        result = self._send(row, "read_name")
        o = result.observation
        if (
            result.status != "observed"
            or type(o) is not dict
            or type(o.get("group_not_found")) is not bool
        ):
            raise ValueError("lost_create_absence_unconfirmed")
        if not o["group_not_found"]:
            return dict(group_not_found=False, list_read="present")
        listing = self._shared_list(row)
        name = RemoteProposal.model_validate_json(row["proposal"]).selection.salad.group
        if name in listing["names"]:
            list_read = "present"
        else:
            list_read = {"complete": "absent", "partial": "absent_partial"}.get(
                listing["list_read"], "unavailable"
            )
        return dict(group_not_found=True, list_read=list_read)

    def _listed_present(self, row):
        """True when this pass already holds a shared list (complete or partial) for ``row``'s
        project that names its reserved group (no new read is made here)."""
        cache = self._pass_lists
        if not cache:
            return False
        p = RemoteProposal.model_validate_json(row["proposal"]).selection.salad
        listing = cache.get((p.organization, p.project))
        return bool(listing) and p.group in listing.get("names", ())

    def _needs_operator_backoff(self, reservation, *, advance=True):
        """ADR 0238: the current read interval of a needs-operator lost create, doubling from
        LOST_CREATE_WATCH_INTERVAL_SECONDS up to LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS
        (``advance`` moves it on after an exact read)."""
        current = self._name_read_backoff.get(reservation, LOST_CREATE_WATCH_INTERVAL_SECONDS)
        if advance:
            self._name_read_backoff[reservation] = min(
                2 * current, LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS
            )
        return current

    def _absence_unconfirmed(self, row, now, reason):
        """ADR 0238: run the clock of a lost create whose absence could not be proven.

        The first unconfirmed attempt starts it (shown in status, ``lost_create_absence``; the
        frame's event log is unchanged until the state below). When it has run
        LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS the frame enters the named ``needs_operator``
        lost-create state: an event naming the frame and the reason, and a frame record, once.
        Nothing is released: the frame stays reserved, recovering and an open billable frame."""
        reservation = row["reservation"]
        if row["provider_id"] or row["lost_create_resolution"]:
            return
        since = row["absence_unconfirmed_since"]
        if since is None or not 0 <= now - since:
            since = now  # a clock that went back restarts the run, never shortens it
        expired = now - since >= LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
        with self.db:
            self.db.execute(
                "UPDATE reservations SET absence_unconfirmed_since=?,absence_unconfirmed_reason=? "
                "WHERE reservation=? AND provider_id IS NULL AND lost_create_resolution IS NULL",
                (since, reason, reservation),
            )
            if expired and not row["absence_needs_operator"]:
                self.db.execute(
                    "UPDATE reservations SET absence_needs_operator=1 WHERE reservation=?",
                    (reservation,),
                )
                detail = dict(
                    frame=reservation,
                    reason=reason,
                    unconfirmed_since=since,
                    clock_seconds=LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS,
                )
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) VALUES(?,?,?,?,?)",
                    (
                        reservation,
                        row["operation"],
                        now,
                        "lost_create_needs_operator",
                        json.dumps(detail, sort_keys=True),
                    ),
                )
                self._frame_note(reservation, "lost_create_needs_operator", detail)
                # The exact read backs off from here (its first read is one interval later).
                self.next_name_read[reservation] = now + self._needs_operator_backoff(reservation)

    def _lost_create_state(self, row):
        """The named state of a never-bound recovering frame (LOST_CREATE_STATES)."""
        if row["absence_needs_operator"]:
            return "needs_operator"
        return "unconfirmed" if row["absence_unconfirmed_since"] is not None else "waiting"

    def _watch_due(self, reservation, now):
        """When this frame's next late-group watch read is due. A frame first seen by this
        process (a restart) is not due at once: its first read is spread over one watch
        interval by a stable per-reservation offset, so a restart never queues every resolved
        frame's read into its first passes. The watch interval itself is unchanged."""
        due = self.next_absence.get(reservation)
        if due is None:
            offset = int(hashlib.sha256(reservation.encode()).hexdigest()[:8], 16)
            due = now + offset % LOST_CREATE_WATCH_INTERVAL_SECONDS
            self.next_absence[reservation] = due
        return due

    def ipc_may_start(self):
        """ADR 0238: whether one more unix IPC call may start in this pass. The first always may
        (the old one-call slot); a further one only while the pass's unix calls are under
        IPC_PASS_CALL_LIMIT and either its unix time is under UNIX_PASS_DRAIN_SECONDS (the
        guarantee HTTPS keeps reserved, so HTTPS traffic can never close this door) or its
        charged IPC time, both channels', is under IPC_PASS_DRAIN_SECONDS (the shared rule)."""
        if self._pass_unix_calls == 0:
            return True
        return self._pass_unix_calls < IPC_PASS_CALL_LIMIT and (
            self._pass_unix_seconds < UNIX_PASS_DRAIN_SECONDS
            or self._pass_ipc_seconds < IPC_PASS_DRAIN_SECONDS
        )

    def note_ipc(self, seconds):
        """Charge one served unix IPC call to the pass's unix share and IPC totals."""
        self._pass_unix_calls += 1
        self._pass_unix_seconds += max(0.0, float(seconds))
        self._charge_ipc(seconds)

    def _charge_ipc(self, seconds):
        self._pass_ipc_calls += 1
        self._pass_ipc_seconds += max(0.0, float(seconds))

    def https_may_start(self):
        """Whether one more HTTPS request may start in this pass. The first always may (the old
        one-request slot); a further one only while the pass's charged HTTPS requests are under
        IPC_PASS_CALL_LIMIT and, while the unix guarantee is open, its HTTPS time (the slot's
        included) is under HTTPS_OWN_DRAIN_SECONDS, or, once it is spent, its whole IPC time is
        under HTTPS_PASS_DRAIN_SECONDS. See HTTPS_PASS_DRAIN_SECONDS for the bound this keeps."""
        slot = self._pass_https_slot_seconds
        if slot is None:
            return True
        if self._pass_ipc_calls - self._pass_unix_calls >= IPC_PASS_CALL_LIMIT:
            return False
        if self._pass_unix_seconds < UNIX_PASS_DRAIN_SECONDS:
            https = self._pass_ipc_seconds - self._pass_unix_seconds
            return https + slot < HTTPS_OWN_DRAIN_SECONDS
        return self._pass_ipc_seconds + slot < HTTPS_PASS_DRAIN_SECONDS

    def note_https(self, seconds):
        """Record one served HTTPS request: the pass's first is the slot (its time recorded, not
        charged); every further one is charged to the pass's IPC time and calls."""
        if self._pass_https_slot_seconds is None:
            self._pass_https_slot_seconds = max(0.0, float(seconds))
        else:
            self._charge_ipc(seconds)

    def mark_loop_live(self):
        """Stamp the loop tick an IPC call is judged against (``admin``'s freshness and the
        reply's ``observed_at``). Called only by the loop thread between frames or after a pass,
        so the tick is the live loop's own; never before this process completed one pass."""
        if self.loop_at is not None:
            self.loop_at = self.clock()

    def _before_midpass_ipc(self):
        """Before the first IPC call between frames: the aggregate cap is enforced first, as at
        the end of a pass, so a call admitted mid-pass never sees an unenforced breach."""
        if self.total_cap_cents is not None:
            self._enforce_total_cap()

    def _drain_ipc_mid_pass(self):
        """ADR 0238: answer pending IPC between two frames of a pass, within the pass's IPC
        budget. An admin call is handled as outside a pass: it never shares the pass's read
        retry windows, its shared group lists or its absence budget."""
        if self.ipc_drain is None or self.loop_at is None:
            return
        if not (self.ipc_may_start() or self.https_may_start()):
            # ADR 0293: a drain point skipped because the pass's budget is spent counts as
            # attended listener time, so a flood that spends the budget never stretches the
            # unattended gap a late record needs. (Defense in depth: nothing is served again
            # until the after-pass drain, which itself ends the stretch.)
            self.end_https_drain()
            return
        saved = (self.retry_windows, self._pass_lists, self._pass_started)
        self.retry_windows = self._pass_lists = self._pass_started = None
        try:
            self.ipc_drain(self._before_midpass_ipc)
        except Exception as error:  # noqa: BLE001 - IPC never aborts the pass
            log_unclosed_refusal(error, "admin")
        finally:
            self.retry_windows, self._pass_lists, self._pass_started = saved

    def pass_metrics(self):
        """ADR 0238: pass-time metrics for guardian health (seconds)."""
        return dict(
            last_pass_seconds=self.last_pass_seconds,
            last_pass_gap_seconds=self.last_pass_gap_seconds,
            max_pass_gap_seconds=self.max_pass_gap_seconds,
            admitted_pass_gap_seconds=self.unseen_run_gap_seconds,
            passes_over_gap=self.passes_over_gap,
            last_over_gap=self.last_over_gap,
            # Both channels' charged calls (the HTTPS slot aside): each channel has its own
            # IPC_PASS_CALL_LIMIT, so this can reach about twice that limit.
            last_pass_ipc_calls=self._pass_ipc_calls,
            # Per frame: the longest interval between two ticks of one frame, and the bound
            # (the guardian's missed-poll clock) it is judged against.
            last_pass_max_frame_tick_seconds=self.last_pass_max_frame_tick_seconds,
            max_frame_tick_seconds=self.max_frame_tick_seconds,
            frame_tick_bound_seconds=self.missed_poll_seconds,
            frame_ticks_over_bound=self.frame_ticks_over_bound,
            # Open billable frames counted at the end of the last pass (None before one).
            open_frames=self.last_pass_open_frames,
            max_open_billable_frames=self.max_open_billable_frames,
            # ADR 0349: only when frames are read side by side.
            **(
                {"frame_read_concurrency": self.frame_read_concurrency}
                if self.frame_read_concurrency > 1
                else {}
            ),
        )

    def _note_frame_tick(self, reservation, at):
        """Record one frame's tick-to-tick interval for guardian health. A finding only."""
        last, self._frame_ticks[reservation] = self._frame_ticks.get(reservation), at
        if last is None or not 0 <= at - last:
            return
        interval = at - last
        self.last_pass_max_frame_tick_seconds = max(
            self.last_pass_max_frame_tick_seconds or 0.0, interval
        )
        self.max_frame_tick_seconds = max(self.max_frame_tick_seconds or 0.0, interval)
        if interval > self.missed_poll_seconds:
            self.frame_ticks_over_bound += 1

    def _note_pass_start(self, started):
        """Record the poll-to-poll gap (pass start to pass start, so it includes the IPC and
        HTTPS work between passes). A gap over the admitted one is a finding: counted, kept as
        ``last_over_gap`` for guardian health, and a closed journal line. It never stops or
        releases anything by itself."""
        last, self._last_pass_start = self._last_pass_start, started
        if last is None or not 0 <= started - last:
            return
        gap = started - last
        self.last_pass_gap_seconds = gap
        self.max_pass_gap_seconds = max(self.max_pass_gap_seconds or 0.0, gap)
        if gap <= self.unseen_run_gap_seconds:
            return
        self.passes_over_gap += 1
        detail = dict(
            gap_seconds=round(gap, 3),
            admitted_gap_seconds=self.unseen_run_gap_seconds,
            max_open_billable_frames=self.max_open_billable_frames,
        )
        self.last_over_gap = dict(detail, at=started)
        # The finding lives in guardian health (``pass_metrics``) and the journal, never in a
        # frame's event log: it is about the service, not about any one reservation.
        print(
            json.dumps(dict(service="salad-guardian", action="pass_over_gap", **detail)),
            file=sys.stderr,
        )

    def _loop_pass(self):
        self._absence_reads_left = LOST_CREATE_READS_PER_PASS
        self._pass_lists = {}
        self._pass_started = self.clock()
        self._pass_ipc_calls, self._pass_ipc_seconds = 0, 0.0
        self._pass_unix_calls, self._pass_https_slot_seconds = 0, None
        self._pass_unix_seconds = 0.0
        self._pass_idle = self._idle_never_bound_frames(self._pass_started)
        self._note_pass_start(self._pass_started)
        self.flush_workload_connections()
        self._drain_start_events()
        self._drain_container_logs()
        self._refresh_shared_prices()
        now = self.clock()
        if self.jwt.refreshed is None or now - self.jwt.refreshed >= 1800:
            try:
                with alarm_budget(2):
                    self.jwt.refresh()
            except Exception:
                pass
        frames = [
            r
            for (r,) in self.db.execute("SELECT reservation FROM reservations").fetchall()
            if r not in self._closed_frames and r not in self._pass_idle
        ]
        if frames:
            # Start each pass one frame later, so the per-pass absence read slot goes round
            # every frame instead of always to the first ones listed.
            start = self._pass_count % len(frames)
            frames = frames[start:] + frames[:start]
        self._pass_count += 1
        self.last_pass_max_frame_tick_seconds = None
        for gone in set(self._frame_ticks) - set(frames):
            del self._frame_ticks[gone]
        for gone in set(self._polled_at) - set(frames):
            self._polled_at.pop(gone, None)
            self._slow_poll.discard(gone)
            self._stop_intent_at.pop(gone, None)
        if self.frame_read_concurrency > 1:
            busy = self._loop_batches(frames)
        else:
            busy = self._loop_frames(frames)
        if self.total_cap_cents is not None:
            # After every frame was accounted and polled: the aggregate over all frames.
            self._enforce_total_cap()
        if busy is None:
            # Guardian health (pass metrics): the frames this pass counts as open, judged as
            # the reserve fence judges them. Only this pass's frames: closed ones are final.
            try:
                self.last_pass_open_frames = sum(
                    1 for reservation in frames if self._counts_open(self._row(reservation))
                ) + sum(1 for needs_operator in self._pass_idle.values() if needs_operator)
            except Exception:  # noqa: BLE001 - a metric never fails the pass
                self.last_pass_open_frames = None
        if busy is not None:
            raise busy  # ``loop`` journals it; loop_at is not advanced (admission closed)
        self.loop_at = self.clock()
        self.last_pass_seconds = max(0.0, self.loop_at - self._pass_started)
        self._note_alive(self.loop_at)

    def _loop_frames(self, frames):
        """The serial pass: every frame's whole turn, one after the other. Returns the last
        locked-database error, or None."""
        busy = None
        for index, reservation in enumerate(frames):
            if index:
                # ADR 0238: pending heartbeats and ready calls are answered between frames.
                self._drain_ipc_mid_pass()
            try:
                # Each frame judges its clocks at its own start: a heartbeat answered between
                # frames is never later than this frame's ``now``.
                at = self.clock()
                self._note_frame_tick(reservation, at)
                self._loop_frame(reservation, at)
            except Exception as error:  # never KeyboardInterrupt/SystemExit
                # One frame's failure never aborts the pass for the others nor skips the
                # aggregate cap below: that frame is failed closed and reported.
                self._loop_frame_failed(reservation, error)
                if is_db_busy(error):
                    # ADR 0287: the frame is still failed closed above; a locked service
                    # database also keeps admission closed (the pass reads unready below).
                    busy = error
        return busy

    def _loop_batches(self, frames):
        """The pass with concurrent frame reads (ADR 0349), ``frame_read_concurrency`` frames at
        a time. Only the provider reads of the frames to be polled run beside each other; every
        decision, database write, custody step and stop stays on this thread, in frame order.

        IPC is answered between batches, never inside one: nothing may change a frame (a cancel,
        a start admission, a custody call's own read) between its read and its judgement. A
        frame's failure is handled as in the serial pass and never reaches another frame."""
        busy = None
        size = self.frame_read_concurrency
        for first in range(0, len(frames), size):
            if first:
                self._drain_ipc_mid_pass()
            planned = {}
            self._planned_polls = 0
            try:
                for reservation in frames[first : first + size]:
                    try:
                        at = self.clock()
                        self._note_frame_tick(reservation, at)
                        plan = self._frame_plan(reservation, at)
                    except Exception as error:  # never KeyboardInterrupt/SystemExit
                        self._loop_frame_failed(reservation, error)
                        if is_db_busy(error):
                            busy = error
                        continue
                    if plan is not None:
                        planned[reservation] = (at, *plan)
                        self._planned_polls += 1
                self._planned_polls = 0
                self._read_frames(planned)
                for reservation, (at, row, promoted) in planned.items():
                    try:
                        if not self._start_may_be_in_flight(reservation):
                            self._frame_poll(reservation, at, row, promoted)
                    except Exception as error:  # never KeyboardInterrupt/SystemExit
                        self._loop_frame_failed(reservation, error)
                        if is_db_busy(error):
                            busy = error
                    finally:
                        # Each read serves its own frame's turn or nothing.
                        self._frame_reads.pop(reservation, None)
                        self._read_began = None
            finally:
                self._planned_polls, self._read_began = 0, None
                self._frame_reads.clear()
        return busy

    def _read_frames(self, planned):
        """Make the batch's provider reads side by side and keep each answer or failure for its
        own frame's turn (``_send``). At most ``frame_read_concurrency`` read threads are ever
        alive; a frame without one, and a batch of one, reads in its turn as the serial pass."""
        self._frame_read_threads = [t for t in self._frame_read_threads if t.is_alive()]
        room = self.frame_read_concurrency - len(self._frame_read_threads)
        if len(planned) < 2 or room < 2:
            return
        # The kept-open connection stays this thread's; the read threads open their own.
        self.provider_session.bind()
        started = []
        for reservation, (_, row, promoted) in list(planned.items())[:room]:
            read = _FrameRead(row["provider_id"], self.clock())
            thread = threading.Thread(
                target=self._read_frame,
                args=(read, dict(row), promoted),
                name="frame-read",
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError:
                break  # no thread to be had: the rest read in their turn
            self._frame_read_threads.append(thread)
            started.append((reservation, read, thread))
        give_up = time.monotonic() + FRAME_READ_WAIT_SECONDS
        for reservation, read, thread in started:
            thread.join(max(0.0, give_up - time.monotonic()))
            # A read not finished in time failed by timing out; its late answer is never used.
            self._frame_reads[reservation] = (
                read
                if read.done
                else _FrameRead(read.provider_id, read.began, TimeoutError("service_deadline"))
            )

    def _read_frame(self, read, row, promoted):
        """One frame's read, on its own thread: the provider request and nothing else."""
        try:
            with (
                self._calling("poll_stopping" if row["recovery"] else "poll"),
                self._promoted(promoted),
            ):
                read.result = self._bounded_send(row, "read_instance", read.provider_id)
        except Exception as error:  # noqa: BLE001 - raised again in the frame's turn
            read.error = error
        read.done = True

    def _start_may_be_in_flight(self, reservation):
        """True when this frame's early read must not be judged: it shows a stopped group of a
        frame being stopped that never ran, while a create or start admitted just before may
        still land (DISPATCH_CHAIN_SECONDS). Judged, it would confirm a stop the start then
        undoes. The frame stays due, so the next pass reads it again; the window is short and
        nothing new is admitted to a frame that is being stopped."""
        read = self._frame_reads.get(reservation)
        observation = getattr(getattr(read, "result", None), "observation", None)
        if type(observation) is not dict or observation.get("state") != "stopped":
            return False
        row = self._row(reservation)
        if row["seen_running"] or row["begun"] or row["last_ready_at"] is None:
            return False
        if read.began > row["last_ready_at"] + DISPATCH_CHAIN_SECONDS:
            return False
        return bool(row["recovery"]) or self.guardian.status(row["operation"])["reason"] != "armed"

    def _idle_never_bound_frames(self, now):
        """Settled never-bound frames this pass skips: closed by an earlier pass of this process
        with no watch read due before ``now`` (``_idle_never_bound``), and still carrying the
        exact unbound resolution they were judged on. One narrow read of the reservations table,
        never a full row. Returns {reservation: watch_needs_operator} (the frame still counts
        open in the pass metrics while it needs an operator, as ``_counts_open``)."""
        if not self._idle_never_bound:
            return {}
        idle, kept = {}, {}
        for name, provider_id, resolution, needs_operator in self.db.execute(
            "SELECT reservation,provider_id,lost_create_resolution,watch_needs_operator "
            "FROM reservations"
        ).fetchall():
            entry = self._idle_never_bound.get(name)
            # A changed row (voided, re-resolved, bound) or a due watch read: visited by this
            # pass and judged again there. A frame no longer in the table is forgotten.
            if (
                entry is None
                or provider_id
                or not resolution
                or entry[0] != resolution
                or now >= entry[1]
            ):
                continue
            kept[name] = entry
            idle[name] = bool(needs_operator)
        self._idle_never_bound = kept
        return idle

    def _loop_frame_failed(self, reservation, error):
        """Fail one frame closed after its pass raised, and record only the error's type name.

        The frame is fenced exactly like one whose reads cannot be trusted (``_exposure_fence``:
        recovery, budget fence, writers closed, stop requested); a bound frame's stop is then
        driven by a throttled best-effort poll, since the raise may have skipped this pass's
        poll. A frame that keeps raising is re-fenced on every pass (idempotent) and stays
        visible in status as ``last_loop_frame_failure``. The event is deduplicated per type
        per WORKLOAD_REFUSAL_DEDUP_SECONDS; the frame record keeps each type once. Nothing
        here raises: a failure of the fence or the record counts a diagnostic write failure."""
        name = type(error).__name__
        code = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) else "Exception"
        row = None
        try:
            row = self._row(reservation)
            self._exposure_fence(row, cause="loop_frame_failed")
        except Exception:
            self.diagnostic_write_failures += 1
            try:  # the flags alone, when the row or the fence's later steps failed
                with self.db:
                    self._first_recovery_cause(reservation, "loop_frame_failed")
                    self.db.execute(
                        "UPDATE reservations SET recovery=1,budget_fenced=1,rate_unknown=1 "
                        "WHERE reservation=?",
                        (reservation,),
                    )
            except Exception:
                self.diagnostic_write_failures += 1
        if row is not None and row["provider_id"]:
            now = self.clock()
            if now >= self.next_poll.get(reservation, 0):
                self.next_poll[reservation] = now + 5
                try:
                    with self._calling("poll_stopping"):
                        self.guardian.tick(row["operation"])
                except Exception:
                    pass  # no failed observation is a confirmed stop; the next pass retries
        try:
            now = self.clock()
            last = self.db.execute(
                "SELECT at FROM events WHERE reservation=? AND kind='loop_frame_failed' "
                "AND detail=? ORDER BY sequence DESC LIMIT 1",
                (reservation, code),
            ).fetchone()
            with self.db:
                if not (last and 0 <= now - last[0] < WORKLOAD_REFUSAL_DEDUP_SECONDS):
                    self.db.execute(
                        "INSERT INTO events(reservation,operation,at,kind,detail) "
                        "VALUES(?,?,?,'loop_frame_failed',?)",
                        (reservation, row["operation"] if row else None, now, code),
                    )
                self._frame_note(reservation, "loop_frame_failed", {"error_type": code}, once=True)
        except Exception:
            self.diagnostic_write_failures += 1

    @contextmanager
    def _promoted(self, promoted):
        """Mark this thread's poll requests as promoted (limiter class P1)."""
        local = getattr(self, "_purpose", None)
        if local is None or not promoted:
            yield
            return
        local.promoted = True
        try:
            yield
        finally:
            local.promoted = False

    def _poll_rate_decision(self, row, now):
        """``send``, ``defer`` (skip this pass) or ``promote`` (send as P1) for a due poll.

        A poll is deferred only when the limiter has no P2 room, the guardian is not stopping
        the frame, its last completed tick is younger than POLL_MAX_DEFER_SECONDS (running) or
        POLL_MAX_DEFER_PRESTART_SECONDS (not yet seen running), and the measured pass pace
        leaves room before the missed-poll bound. A skip never moves ``last_poll``."""
        limiter = getattr(self, "limiter", None)
        # Polls of this batch already decided but not yet sent hold their room (ADR 0349).
        if limiter is None or limiter.admit("P2", 2 * (1 + getattr(self, "_planned_polls", 0))):
            return "send"
        try:
            state = self.guardian.db.execute(
                "SELECT last_poll,stopping FROM assignments WHERE operation=?",
                (row["operation"],),
            ).fetchone()
        except Exception:
            state = None
        pace = [g for g in (self.last_pass_gap_seconds, self.last_pass_seconds) if g is not None]
        if state is not None and not state[1] and state[0] is not None and pace:
            since = now - float(state[0])
            bound = (
                POLL_MAX_DEFER_SECONDS
                if row["first_running_at"] is not None
                else POLL_MAX_DEFER_PRESTART_SECONDS
            )
            if 0 <= since < bound and since + 2 * max(pace) + 10 <= self.missed_poll_seconds:
                limiter.note_deferred("P2")
                return "defer"
        if state is not None and state[1]:
            return "send"  # a stopping frame's tick is never held back
        limiter.note_promoted()
        return "promote"

    def _loop_frame(self, reservation, now):
        """One frame's share of a guardian pass: account, poll, stop and close checks."""
        planned = self._frame_plan(reservation, now)
        if planned is not None:
            self._frame_poll(reservation, now, *planned)

    def _frame_plan(self, reservation, now):
        """The first half of a frame's turn: account, price, expire, and decide its poll.
        ``(row, promoted)`` when the frame is to be polled now, else None (nothing more to do)."""
        row = self._row(reservation)
        if self._lost_create_closed(row):
            # The late-group watch must run even when closing fails: this frame has no
            # provider_id, so nothing else ticks it. A close or drop failure is recorded
            # after the watch (fail closed via _loop_frame_failed) and retried on the next
            # pass; it is not re-raised, so the frame is failed exactly once per pass.
            close_error = None
            try:
                if self.inputs:
                    self.inputs.drop(row["operation"])
            except Exception as error:
                close_error = error
            try:
                # Idempotent: an interrupted resolution never leaves writers open. Once closed
                # by this process it is not redone (a closed scope never reopens).
                if self._writers_closed.get(reservation) != row["binding"]:
                    self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
                    self._writers_closed[reservation] = row["binding"]
            except Exception as error:
                close_error = close_error or error
            watching = None
            try:
                resolved_at = json.loads(row["lost_create_resolution"])["resolved_at"]
                # A needs-operator frame keeps being read past the 24 h window, so a provider
                # that answers again ends the state without hands (ADR 0228).
                watching = (
                    now - resolved_at < LOST_CREATE_WATCH_SECONDS or row["watch_needs_operator"]
                )
                if watching and now >= self._watch_due(reservation, now):
                    # Reads and slots are taken inside (a complete shared list needs none).
                    self._watch_lost_create(row, now)
            except Exception as error:
                close_error = close_error or error
            if close_error is not None:
                self._loop_frame_failed(reservation, close_error)
            elif watching is not None:
                # Nothing more to do on this frame until its next watch read is due (never,
                # once the watch has ended): later passes skip it until then
                # (``_idle_never_bound_frames``).
                self._idle_never_bound[reservation] = (
                    row["lost_create_resolution"],
                    self.next_absence.get(reservation, now) if watching else math.inf,
                )
            return
        self._account(row)
        if self.inputs and row["recovery"]:
            self.inputs.drop(row["operation"])
        if row["provider_id"]:
            try:
                if self.guardian.status(row["operation"])["status"] in {
                    "stopped",
                    "reconciled",
                }:
                    if self.inputs:
                        self.inputs.drop(row["operation"])
                    self.next_close_check.pop(reservation, None)
                    # ADR 0238: the terminal record (the settled-cleanup age anchor) is written
                    # when the loop first sees the frame final, not only on a status call.
                    self._frame_record(reservation, self.guardian.status(row["operation"]))
                    # Closed for good (stopped and reconciled are final): its close duties are
                    # done, so later passes of this process skip it (``_loop_pass``).
                    self._closed_frames.add(reservation)
                    return
            except ValueError:
                pass
        # The first reason this pass finds is the frame's stop cause, never left unrecorded.
        if now < row["heartbeat"]:
            expired = "clock_uncertain"
        elif now >= self._stop_deadline(row):
            expired = "deadline"
        elif now - row["heartbeat"] >= self.heartbeat_silence_seconds:
            expired = "heartbeat_silence"
        else:
            expired = None
        if now >= self.next_rate.get(reservation, 0):
            try:
                self._budget(row, refresh=True, tolerate=True)
            except Exception:
                expired = expired or "rate_unknown"
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET budget_fenced=1,rate_unknown=1 "
                        "WHERE reservation=?",
                        (reservation,),
                    )
            self.next_rate[reservation] = self.clock() + 5
        if expired and not row["recovery"]:
            with self.db:
                self._first_recovery_cause(reservation, expired)
                self.db.execute(
                    "UPDATE reservations SET recovery=1 WHERE reservation=?", (reservation,)
                )
            row["recovery"] = 1
            if self.inputs:
                self.inputs.drop(row["operation"])
        if not row["provider_id"]:
            if row["recovery"]:
                # Lost-create recovery is read by immutable reserved name only.
                throttled = bool(row["absence_needs_operator"]) and not self._listed_present(row)
                try:
                    if self._listed_absent(row):
                        # ADR 0228: this pass's complete shared list has no such name, so the
                        # exact read could only fail; skip it and take the unbound path below.
                        raise ValueError("provider_unknown")
                    if throttled and now < self.next_name_read.get(reservation, 0):
                        # ADR 0238: a needs-operator frame's exact read backs off.
                        raise ValueError("provider_unknown")
                    if throttled:
                        self.next_name_read[reservation] = now + self._needs_operator_backoff(
                            reservation
                        )
                    # ADR 0309: a 404 here is the expected answer for a group that was never
                    # created, so this read is tried once and is not provider read-health.
                    with self._calling("probe"):
                        self._provider(row, health=False)
                    row = self._row(reservation)
                    self.guardian.arm(self._assignment(row), stop_only=True)
                    # v0.150.0 R2: the tick runs on the next pass, so this turn stays at the
                    # probe's requests (EXTRA_FRAME_PASS_REQUESTS). Such a group was never
                    # started (a start needs ``ready``, which recovery refuses): nothing bills.
                    self.next_poll[reservation] = 0
                    return
                except Exception:
                    self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
                    row = self._row(reservation)
                    margin = now >= self._lost_create_eligible_at(row)
                    eligible = self._rejection_eligible_at(row)
                    rejected = eligible is not None and now >= eligible
                    never_ready = self._never_ready_eligible(row, now)
                    if (
                        not row["provider_id"]
                        and (margin or rejected or never_ready)
                        and now >= self.next_absence.get(reservation, 0)
                        and self._absence_read_slot()
                    ):
                        self.next_absence[reservation] = now + (
                            self._needs_operator_backoff(reservation, advance=False)
                            if row["absence_needs_operator"]
                            else LOST_CREATE_READ_SECONDS
                        )
                        self._absence_unconfirmed_reason = None
                        try:
                            # Past the margin the ordinary path applies even after
                            # a reported rejection; before it only a fast path: a
                            # reported rejection, else a reservation never made ready.
                            self._resolve_lost_create(
                                row,
                                rejected=not margin and rejected,
                                never_ready=not margin and not rejected,
                            )
                        except ValueError as error:
                            # Stays reserved and blocking; an unproven absence runs its clock.
                            if str(error) in {
                                "lost_create_absence_unconfirmed",
                                "lost_create_group_listed",
                            }:
                                self._absence_unconfirmed(
                                    self._row(reservation),
                                    now,
                                    self._absence_unconfirmed_reason or "read_failed",
                                )
                            # The refusal's closed reason is receipted once per reason.
                            self._note_refusal(reservation, error)
                            # ADR 0288: past route deadline + the held-close margin, an absence
                            # that stayed unprovable closes held at the cap (never 0 cents).
                            self._close_unconfirmed_held(self._row(reservation), self.clock())
                        except Exception as error:
                            # Stays reserved and blocking; the reason is receipted once.
                            self._note_refusal(reservation, error)
                    return
            else:
                return
        if row["recovery"]:
            self.guardian.arm(self._assignment(row), stop_only=True)
            self._cancel(row["operation"])
        else:
            self.guardian.arm(self._assignment(row))
        state = self.guardian.status(row["operation"])
        urgent = row["recovery"] and state["status"] == "armed"
        if (
            now < self.next_poll.get(reservation, 0)
            and not urgent
            and not self._slow_poll_overdue(reservation, now)
        ):
            return
        promoted = False
        if not urgent and not row["recovery"]:
            decision = self._poll_rate_decision(row, now)
            if decision == "defer":
                return  # skipped for rate: not a failed read; next_poll and last_poll unchanged
            promoted = decision == "promote"
        return row, promoted

    def _frame_poll(self, reservation, now, row, promoted):
        """The second half: the guardian's tick (observe, judge, stop) and the close check."""
        unseen_before = row["last_unseen_at"]
        read = getattr(self, "_frame_reads", {}).get(reservation)
        tick_at = self.clock() if read is None else read.began
        self._polled_at[reservation] = tick_at
        try:
            stops = getattr(self, "_stops_sent", 0)
            with (
                self._calling("poll_stopping" if row["recovery"] else "poll"),
                self._promoted(promoted),
            ):
                self.guardian.tick(row["operation"])
            after = self.guardian.status(row["operation"])
            if after["status"] == "stopped":
                self._account(self._row(reservation), force=True)
            elif after["status"] == "unknown" and (
                after["allocation_uncertain"] or self._row(reservation)["allocation_uncertain"]
            ):
                # The guardian cannot self-confirm after an allocation change, but
                # the provider's exact read can end the spend: stop retrying the
                # stop, freeze accrual, release the fence (custody stays unsealed).
                # Throttled: the close check is one more exact provider read. v0.150.0 R1: never
                # in a turn whose tick sent a stop; it runs on a later pass.
                if getattr(self, "_stops_sent", 0) == stops and now >= self.next_close_check.get(
                    reservation, 0
                ):
                    self.next_close_check[reservation] = now + CLOSE_CHECK_SECONDS
                    try:
                        self._close_uncertain_stopped(self._row(reservation))
                    except ValueError:
                        pass  # still running, unreadable or ambiguous: keep stopping
        except Exception:
            # No failed observation/custody write is a confirmed stop.
            pass
        self._watch_container_exit(reservation)
        self._read_start_events(reservation)
        # A pre-start read failure being retried across polls backs off (bounded).
        try:
            backoff = self.guardian.read_retry_backoff(row["operation"])
        except Exception:
            backoff = None
        interval = self._poll_interval(reservation, row["operation"], unseen_before, tick_at)
        self.next_poll[reservation] = self.clock() + max(interval, backoff or 0)

    def _poll_interval(self, reservation, operation, unseen_before, tick_at):
        """Lane 6: the loop's next provider-poll interval for one frame, from the row re-read
        after this tick. Anything not positively before-running or stopping is polled at the
        running cadence; a failed, empty or ambiguous read never selects the slow one."""
        self._slow_poll.discard(reservation)
        try:
            row = self._row(reservation)
            state = self.guardian.status(operation)
        except Exception:
            return RUNNING_POLL_SECONDS
        armed = state["status"] == "armed" and state["reason"] == "armed"
        if state["status"] not in {"stopped", "reconciled"} and (row["recovery"] or not armed):
            started = self._stop_intent_at.setdefault(reservation, tick_at)
            if tick_at - started < STOP_CONFIRM_FAST_SECONDS:
                return STOP_CONFIRM_POLL_SECONDS
            return RUNNING_POLL_SECONDS
        unseen = row["last_unseen_at"]
        if (
            row["provider_id"]
            and armed
            and not row["recovery"]
            and row["first_running_at"] is None
            and not row["seen_running"]
            and not row["begun"]
            and not row["input_requests"]
            and not row["output_requests"]
            and row["allocation_pending"] is None
            and not row["allocation_uncertain"]
            # This tick's own read positively showed nothing running (it advanced the clock).
            and unseen is not None
            and unseen != unseen_before
            and unseen >= tick_at
        ):
            self._slow_poll.add(reservation)
            return self.prestart_poll_seconds
        return RUNNING_POLL_SECONDS

    def _slow_poll_overdue(self, reservation, now):
        """Lane 6 (the measured-pace guard): a frame on the slow cadence is ticked anyway when
        waiting for its next slot could bring its tick-to-tick interval near the missed-poll
        bound, judged with the recent pass gap."""
        last = self._polled_at.get(reservation)
        if reservation not in self._slow_poll or last is None:
            return False
        gap = self.last_pass_gap_seconds or 0
        return (now - last) + 2 * gap + 10 > self.missed_poll_seconds

    def _input(self, row, body):
        """Serve the held, verified snapshot to the identity-checked bound workload."""
        kind = body.get("request")
        if (
            self.inputs is None
            or not row["begun"]
            or row["recovery"]
            or row["budget_fenced"]
            or row["rate_unknown"]
            or kind not in {"manifest", "chunk"}
        ):
            # Only after begin-once (defense in depth: the ticket alone already scopes it).
            # The loop re-reads the published rate every five seconds and sets these
            # fences; unlike begin-once, input calls add no Salad rate read of their own.
            raise ValueError("workload_rejected")
        allowed = (
            {"binding", "request"}
            if kind == "manifest"
            else {"binding", "request", "seq", "offset", "length"}
        )
        if set(body) != allowed:
            raise ValueError("workload_rejected")
        if kind == "manifest":
            return self.inputs.manifest(row["operation"])
        return self.inputs.chunk(row["operation"], body["seq"], body["offset"], body["length"])

    def input_reply_failed(self, body, result):
        """The handler could not send an input reply: refund its served-byte charge."""
        if self.inputs is None or type(body) is not dict or type(result) is not dict:
            return
        binding = body.get("binding")
        operation = binding.get("operation") if type(binding) is dict else None
        if type(operation) is str and result.get("schema") == "tessera.input-range.v1":
            self.inputs.refund(operation, result.get("length"))

    def _workload_connections(self, row):
        # The stored counts plus those still held in memory since the last pass's flush.
        pending = self._conn_pending.get(row["reservation"], {})
        counts = {
            key: min(1_000_000, (row.get(column) or 0) + pending.get(column, 0))
            for key, column in CONNECTION_COLUMNS.items()
        }
        first = row.get("first_bound_at")
        if first is None:
            first = pending.get("first_bound_at")
        running = row.get("seen_running_at")
        if type(first) in (int, float) and type(running) in (int, float):
            # B5: whole seconds from the instance first seen running to the first call that
            # authenticated (a start-up identity fetch slower than this shows up here).
            counts["first_bound_after_running_seconds"] = min(
                1_000_000, max(0, int(first - running))
            )
        base = self._header_drops_at_bind.get(row["reservation"])
        if base is not None:
            counts["header_drops_since_bind"] = max(
                0, self.https_connections["header_alarm_drops"] - base
            )
        return counts

    def note_connection(self, kind):
        """Count one guardian-wide HTTPS connection event (closed ``kind``). Never raises."""
        if kind in self.https_connections:
            self.https_connections[kind] = min(10**9, self.https_connections[kind] + 1)

    def _note_workload_bound(self, row):
        """ADR 0315 (B4): one call authenticated and bound to this frame. Never raises; held
        in memory until the pass's flush (no database write on the call)."""
        reservation = row["reservation"]
        self._reply_reservation = reservation
        if reservation not in self._header_drops_at_bind:
            if len(self._header_drops_at_bind) >= 4096:
                self._header_drops_at_bind.pop(next(iter(self._header_drops_at_bind)))
            self._header_drops_at_bind[reservation] = self.https_connections["header_alarm_drops"]
        pending = self._bump_connection(reservation, "workload_conn_bound")
        if row.get("first_bound_at") is None and "first_bound_at" not in pending:
            pending["first_bound_at"] = float(self.clock())

    def workload_reply_done(self, sent, path=None):
        """ADR 0315 (B4): the handler sent (``sent``) or was cut off writing the reply to the
        call last bound to a frame; a cut-off reply to an input call (``path`` INPUT_PATH) is
        also counted as an input cut-off. Never raises; a call never bound counts nowhere."""
        reservation, self._reply_reservation = self._reply_reservation, None
        if reservation is not None:
            self._bump_connection(
                reservation, "workload_conn_served" if sent else "workload_conn_cut_off"
            )
            if not sent and path == INPUT_PATH:
                self._bump_connection(reservation, "workload_conn_input_cut_off")
            if not sent and path in OUTPUT_CALL_PATHS and self._output_call_late:
                # ADR 0328: only a reply the guardian began after the client timeout on its own
                # clock; a client that hangs up on a fast answer counts nowhere.
                self._note_output_trouble(reservation, "output_cut_off")
        self._output_call_late = False

    def _bump_connection(self, reservation, column):
        pending = self._conn_pending.setdefault(reservation, {})
        pending[column] = min(1_000_000, pending.get(column, 0) + 1)
        return pending

    def flush_workload_connections(self):
        """ADR 0315 (B4): write the per-frame connection counts held in memory, once per loop
        pass and in one transaction (never one commit per call). Never raises; on a failed
        write the counts stay held for the next pass."""
        if not self._conn_pending:
            return
        try:
            with self.db:
                for reservation, pending in self._conn_pending.items():
                    for column in CONNECTION_COLUMNS.values():
                        if pending.get(column):
                            self.db.execute(
                                f"UPDATE reservations SET {column}="
                                f"MIN(COALESCE({column},0)+?,1000000) WHERE reservation=?",
                                (pending[column], reservation),
                            )
                    if pending.get("first_bound_at") is not None:
                        self.db.execute(
                            "UPDATE reservations SET first_bound_at=? "
                            "WHERE reservation=? AND first_bound_at IS NULL",
                            (pending["first_bound_at"], reservation),
                        )
        except Exception:  # noqa: BLE001 - a diagnostic write never fails the pass
            self.diagnostic_write_failures += 1
            return
        self._conn_pending = {}

    def workload(self, path, body, token, accepted_at=None):
        """Bound-workload request; a refusal's closed code is recorded for diagnosis."""
        self._reply_reservation = None
        self._output_call_late = False
        try:
            return self._workload(path, body, token, accepted_at)
        except Exception as error:
            self._record_workload_refusal(body, refusal_code(error))
            raise

    def _begin_once_transient(self, row, proposal, token, error):
        """ADR 0336: True when a begin-once refusal is only the guardian's own transient read
        trouble, so it may be answered 503 (``custody_transient``) instead of 401.

        Called only for the fresh provider read (a rate-read failure never reaches here:
        ``_budget`` tolerates it within the stale-rate window, then fences). All of these must
        hold, else the refusal keeps its 401: ``error`` is a transient provider read failure or
        timeout (``is_transient_read_failure``: a ``provider_unknown`` that is not
        deterministic, or a ``TimeoutError`` such as the request alarm firing during the
        read); the frame, re-read now, is
        still the same unfenced frame (no recovery, no budget fence, same group, inside its stop
        deadline), with a bound machine and no uncertain allocation; the guardian's assignment
        is still armed; and the token verifies for exactly that organization, project, group and
        bound machine. A frame whose machine is not bound yet cannot be proven to be this
        caller's, so it stays 401. Never raises."""
        try:
            if not is_transient_read_failure(error):
                return False
            current = self._row(row["reservation"])
            if (
                current["recovery"]
                or current["budget_fenced"]
                or not current["provider_id"]
                or current["provider_id"] != row["provider_id"]
                or not current["machine"]
                or current["allocation_uncertain"]
                or self.clock() >= self._stop_deadline(current)
            ):
                return False
            state = self.guardian.status(current["operation"])
            if state["status"] != "armed" or state["allocation_uncertain"]:
                return False
            salad = proposal.selection.salad
            self.jwt.verify(
                token,
                organization_id=self.organization_ids[salad.organization],
                organization_name=salad.organization,
                project_name=salad.project,
                group_id=current["provider_id"],
                group_name=salad.group,
                machine_id=current["machine"],
            )
            return True
        except Exception:  # noqa: BLE001 - any doubt keeps the definite 401
            return False

    def _note_workload_read_failure(self, row):
        """Count one bound-workload call refused on a failed provider read. A read failure
        after the frame's first recorded stop counts but never moves the time (ADR 0328, as
        ``_note_output_trouble``): calls that go on after a failure report cannot erase the
        lead of the read failure that came before it. Never raises."""
        try:
            stopped = self._first_stop_at(row["reservation"]) is not None
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET workload_read_failures="
                    "COALESCE(workload_read_failures,0)+1"
                    + ("" if stopped else ",workload_read_failure_at=?")
                    + " WHERE reservation=?",
                    (row["reservation"],) if stopped else (self.clock(), row["reservation"]),
                )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the refusal
            self.diagnostic_write_failures += 1

    def _note_input_heartbeat_refusal(self, row):
        """Count one bound input call refused only on the platform's stale controller heartbeat
        (``input_heartbeat_refusals``), so control can name a short pull it ended. Never
        raises."""
        try:
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET input_heartbeat_refusals="
                    "MIN(COALESCE(input_heartbeat_refusals,0)+1,1000000) WHERE reservation=?",
                    (row["reservation"],),
                )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the refusal
            self.diagnostic_write_failures += 1

    def _note_workload_timing(self, row, path, late):
        """ADR 0293: after a call is authenticated for this frame. A late begin-once/retain is
        counted on this frame only (``workload_late`` +1, ``workload_late_at``,
        ``workload_late_last``=1); a begin-once counts only while the frame is not yet begun, and
        a retain only on the frame's first retain attempt (``retain_attempted``, set by any
        authenticated retain whatever its timing), so repeated begins or retains can never fish
        for a slow stretch. A first retain refused or answered on time spends the frame's only
        chance of a late record (fails closed). Any call served on time (``late`` False) clears
        ``workload_late_last`` (the client reached the guardian after the late one); ``late``
        None (the wait is unknown) records and clears nothing. Never raises (a diagnostic write
        never masks the call's own answer).

        ADR 0328: a late output-plan/output-chunk call (always authenticated by its charge) is
        counted in ``output_late`` instead, once per call; ``workload_late`` never counts it."""
        if late is True and path in OUTPUT_CALL_PATHS and not self._output_call_late:
            self._output_call_late = True
            self._note_output_trouble(row["reservation"], "output_late")
        try:
            first_retain = False
            if path == "/v1/workload/output":
                with self.db:
                    first_retain = (
                        self.db.execute(
                            "UPDATE reservations SET retain_attempted=1 WHERE reservation=? "
                            "AND COALESCE(retain_attempted,0)=0",
                            (row["reservation"],),
                        ).rowcount
                        == 1
                    )
            if late and (
                first_retain or (path == "/v1/workload/begin-once" and not row.get("begun"))
            ):
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET workload_late=COALESCE(workload_late,0)+1,"
                        "workload_late_at=?,workload_late_last=1 WHERE reservation=?",
                        (self.clock(), row["reservation"]),
                    )
            elif late is False and row.get("workload_late_last"):
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET workload_late_last=0 WHERE reservation=?",
                        (row["reservation"],),
                    )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the answer
            self.diagnostic_write_failures += 1

    def _first_stop_at(self, reservation):
        """ADR 0328: the guardian's clock at the frame's first recorded stop: a non-zero exit
        seen, a stop requested, or the workload's own failure report accepted; None before."""
        found = self.db.execute(
            "SELECT MIN(at) FROM frame_records WHERE reservation=? "
            "AND kind IN ('container_exited_nonzero','stop_requested')",
            (reservation,),
        ).fetchone()
        failed = self.db.execute(
            "SELECT workload_failed_at FROM reservations WHERE reservation=?", (reservation,)
        ).fetchone()
        times = [
            value
            for value in (found[0] if found else None, failed[0] if failed else None)
            if value is not None
        ]
        return min(times) if times else None

    def _note_output_trouble(self, reservation, column):
        """ADR 0328: count one late answer (``output_late``) or one cut-off late reply
        (``output_cut_off``) of an authenticated output call on this frame, with its time. An
        event after the frame's first recorded stop counts but never moves the time (uploads
        that go on after a failure report cannot make older trouble look recent or erase it).
        Never raises."""
        try:
            stopped = self._first_stop_at(reservation) is not None
            with self.db:
                self.db.execute(
                    f"UPDATE reservations SET {column}=MIN(COALESCE({column},0)+1,1000000)"
                    + ("" if stopped else ",output_trouble_at=?")
                    + " WHERE reservation=?",
                    (reservation,) if stopped else (self.clock(), reservation),
                )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the answer
            self.diagnostic_write_failures += 1

    def _note_output_answer(self, path, mark, started, error):
        """ADR 0328: the service finished handling one call whose binding matched a frame
        (``error`` when it is refusing it). A refusal for the call's own content is recorded
        with its time; an authenticated output call answered more than the client timeout after
        the service began handling it (after the body was read, on the guardian's clock, so
        neither a slow sender nor a flood can make it so) is counted late. Never raises."""
        try:
            reservation = mark["reservation"]
            code = None if error is None else refusal_code(error)
            output = path in OUTPUT_CALL_PATHS and mark.get("output_authenticated")
            if code in CONTENT_REFUSALS and (output or mark.get("bound")):
                counted = output and code in OUTPUT_CONTENT_REFUSALS
                counted = counted or (path == "/v1/workload/output" and code == "output_rejected")
                with self.db:
                    self.db.execute(
                        "UPDATE reservations SET content_refusal_at=?,output_content_refused="
                        "MIN(COALESCE(output_content_refused,0)+?,1000000) WHERE reservation=?",
                        (self.clock(), 1 if counted else 0, reservation),
                    )
            if (
                output
                and not self._output_call_late
                and self.clock() - started > WORKLOAD_CLIENT_TIMEOUT_SECONDS
            ):
                self._output_call_late = True
                self._note_output_trouble(reservation, "output_late")
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the answer
            self.diagnostic_write_failures += 1

    def _lead_to_first_stop(self, row, at):
        """Whole seconds from ``at`` (guardian clock) to the frame's first recorded stop, or
        None (no time, no stop yet, or the stop came first)."""
        if at is None:
            return None
        stop = self._first_stop_at(row["reservation"])
        if stop is None or stop < at:
            return None
        return int(stop - at)

    def _read_failure_lead(self, row):
        at = row.get("workload_read_failure_at")
        refused = row.get("content_refusal_at")
        if at is None or (refused is not None and refused >= at):
            return None
        return self._lead_to_first_stop(row, at)

    def _workload_late_lead(self, row):
        """ADR 0293: whole seconds from the frame's latest late custody call to the guardian's
        first recorded stop of the frame (its non-zero exit seen, or a stop requested), only
        while no later authenticated call was served on time since that late call (approximately
        the frame's last authenticated call: a later call of unknown wait clears nothing, and
        control's 360 s lead window bounds that); else None. Both
        times are the guardian's own clock, so control can require the late call to fall
        shortly before the exit it would explain."""
        late_at = row.get("workload_late_at")
        if late_at is None or not row.get("workload_late_last"):
            return None
        found = self.db.execute(
            "SELECT MIN(at) FROM frame_records WHERE reservation=? "
            "AND kind IN ('container_exited_nonzero','stop_requested')",
            (row["reservation"],),
        ).fetchone()
        if found is None or found[0] is None or found[0] < late_at:
            return None
        return int(found[0] - late_at)

    def _https_served_late(self):
        """ADR 0293: whether the HTTPS drain now running began after the loop left its listener
        unattended, on its own frame and provider work, for more than the client timeout in one
        stretch. Time spent serving HTTPS never counts (a drain is attended time, however many
        requests it serves), so neither a flood nor another frame's calls can make it true."""
        gap = self._https_unattended_seconds
        if gap is None or gap <= WORKLOAD_CLIENT_TIMEOUT_SECONDS:
            return False
        # Only the first request the drain serves can be recorded: it waited through the
        # stretch, or arrived within the after-pass drain's first wait (up to server.timeout,
        # about 0.2 s), which still counts it against the stretch before that wait. A later one
        # may have been sent after the drain started (for example by a workload that timed a
        # probe to find a slow pass), so its wait is unknown.
        return True if self._https_drain_served == 0 else None

    def begin_https_drain(self):
        """ADR 0293: an HTTPS drain starts now: keep how long the listener went unattended."""
        attended = self._https_attended_at
        self._https_unattended_seconds = None if attended is None else self.clock() - attended
        self._https_drain_served = 0

    def note_https_request_served(self):
        """ADR 0293: the running drain finished one request (of any kind, any frame's)."""
        self._https_drain_served += 1

    def end_https_drain(self):
        """ADR 0293: an HTTPS drain ended (listener empty, budget spent, or a vanished
        connection): the listener was attended until now."""
        self._https_attended_at = self.clock()
        self._https_unattended_seconds = None

    def _note_last_refusal(self, reservation, read_failure):
        """Record whether the frame's latest refused bound call was an input read failure."""
        try:
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET last_refusal_read_failure=? WHERE reservation=?",
                    (1 if read_failure else 0, reservation),
                )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the refusal
            self.diagnostic_write_failures += 1

    def _last_workload_refusal(self, reservation):
        last = self.db.execute(
            "SELECT detail FROM events WHERE reservation=? AND kind='workload_refused' "
            "ORDER BY sequence DESC LIMIT 1",
            (reservation,),
        ).fetchone()
        return last[0] if last else None

    def _record_workload_refusal(self, body, code):
        """Durable, deduplicated record of why a workload call was refused.

        ADVISORY: this runs before the call's token has bound, and the operation id comes
        from the request body, so a caller that knows an operation id can influence which
        code is recorded for it. It is a diagnostic hint, never evidence of what the
        container did and never an input to any stop, budget or custody decision.

        Only the closed refusal code (never the token, body or provider reply) is kept,
        at most once per code per reservation per WORKLOAD_REFUSAL_DEDUP_SECONDS, so a
        container that retries cannot flood the table. Failures here never mask the
        refusal itself.
        """
        try:
            binding = body.get("binding") if type(body) is dict else None
            operation = binding.get("operation") if type(binding) is dict else None
            if type(operation) is not str:
                return
            row = self._row(operation=operation)
            now = self.clock()
            last = self.db.execute(
                "SELECT at FROM events WHERE reservation=? AND kind='workload_refused' "
                "AND detail=? ORDER BY sequence DESC LIMIT 1",
                (row["reservation"], code),
            ).fetchone()
            if last and 0 <= now - last[0] < WORKLOAD_REFUSAL_DEDUP_SECONDS:
                return
            with self.db:
                self.db.execute(
                    "INSERT INTO events(reservation,operation,at,kind,detail) "
                    "VALUES(?,?,?,'workload_refused',?)",
                    (row["reservation"], operation, now, code),
                )
        except Exception:
            self.diagnostic_write_failures += 1

    def _workload(self, path, body, token, accepted_at=None):
        """Bound-workload request (``_bound_workload``); a refusal of a call whose binding
        matched the frame records whether it was an input read refused on a failed provider
        read (``last_refusal_read_failure``), so control can tell the run's last refusal."""
        mark: dict = {}
        started = self.clock()
        try:
            result = self._bound_workload(path, body, token, accepted_at, mark)
        except BaseException as error:
            if "reservation" in mark:
                self._note_last_refusal(mark["reservation"], mark.get("read_failure", False))
                self._note_output_answer(path, mark, started, error)
            raise
        self._note_output_answer(path, mark, started, None)
        return result

    def _bound_workload(self, path, body, token, accepted_at, mark):
        """Bound-workload request. ``accepted_at`` is the service clock when the
        listener accepted the connection, before the TLS handshake and body read.

        Loop freshness is judged at acceptance: the loop and request handling share
        one thread, so a slow body upload delays the next loop pass but cannot make
        a stale loop look fresh. Deadlines and heartbeats are still judged now.
        """
        request = body["binding"]
        if type(request) is not dict:
            raise ValueError("workload_rejected")
        now = self.clock()
        accepted = now if accepted_at is None else accepted_at
        row = self._row(operation=request.get("operation"))
        proposal = RemoteProposal.model_validate_json(row["proposal"])
        expected = self._request_for(proposal)
        if (
            encoded(request) != encoded(expected)
            or row["recovery"]
            or now >= self._stop_deadline(row)
            or not row["provider_id"]
            or self.loop_at is None
            or type(accepted) not in {int, float}
            or accepted > now
            or accepted - self.loop_at > 2
        ):
            raise ValueError("workload_rejected")
        mark["reservation"] = row["reservation"]
        status = self.guardian.status(row["operation"])
        # Once every output is retained the guardian is stopping; only an exact
        # replay of an already stored chunk may still be acknowledged (read-only).
        # A crash between guardian.complete and the output flag leaves the guardian
        # in this state with output=0; the replay then repairs the flag.
        acknowledging = (
            (
                path == OUTPUT_CHUNK_PATH
                and status["status"] == "unknown"
                and status["reason"] == "output_retained"
            )
            or (
                # After a failure report the stop is under way, but the last file of a partial
                # upload (the diagnostic) still lands within the upload grace; the cause is
                # already recorded, so completing the outputs cannot change the verdict.
                path == OUTPUT_CHUNK_PATH
                and status["status"] == "unknown"
                and status["reason"] == WORKLOAD_FAILED_REASON
            )
            or (
                # A replayed failure report (lost response) is acknowledged once the stop began.
                path == FAILED_PATH
                and status["status"] == "unknown"
                and status["reason"] == WORKLOAD_FAILED_REASON
            )
        )
        if status["allocation_uncertain"] or not (status["status"] == "armed" or acknowledging):
            raise ValueError("workload_rejected")
        if path in {OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH}:
            self._charge_output_request(row, proposal, token)
            mark["output_authenticated"] = True
        if path == INPUT_PATH:
            self._charge_input_request(row, proposal, token)
        if path not in {INPUT_PATH, FAILED_PATH} and self._write_while_pending(row):
            # ADR 0226 item 6 (review R1): a write while a change is unconfirmed fails the change
            # closed once its token is checked against the bound machine and group, before this
            # call's own provider read, so a read that errors or comes back empty cannot leave
            # the write refused on a frame that still looks healthy.
            self.jwt.verify(
                token,
                organization_id=self.organization_ids[proposal.selection.salad.organization],
                organization_name=proposal.selection.salad.organization,
                project_name=proposal.selection.salad.project,
                group_id=row["provider_id"],
                group_name=proposal.selection.salad.group,
                machine_id=row["machine"],
            )
            self._flag_write_while_unconfirmed(row)
            raise ValueError("workload_rejected")
        # Lane 7: an input piece, the output plan or a chunk may be answered from the loop's
        # last good observation (``_custody_cache_hit``); it makes no provider read and so
        # moves no clock. The checks below then run on the bound identity exactly as before.
        cached = self._custody_cache_hit(path, row, status, acknowledging)
        if cached:
            self._note_custody("cached")
        else:
            self._note_custody("fresh")
        # A container may call right after start, before the next loop tick binds
        # its allocation; this fresh read binds a running instance first.
        try:
            with self._calling("custody_fresh"):
                observation, group, allocation, machine = (
                    (
                        {"instances": [{"state": "running"}]},
                        row["provider_id"],
                        row["allocation"],
                        row["machine"],
                    )
                    if cached
                    else self._provider(row)
                )
        except (ValueError, TimeoutError) as error:
            if path == BEGIN_ONCE_PATH and self._begin_once_transient(row, proposal, token, error):
                # ADR 0336: begin-once refused only because the guardian's own fresh provider
                # read failed or timed out, on an unfenced armed frame whose token verifies for
                # its bound group and machine: counted like the other custody paths and
                # answered 503, so the runtime's keyed begin-once retry rides it out.
                mark["read_failure"] = True
                self._note_workload_read_failure(row)
                error.custody_transient = True
            elif path in PROVIDER_READ_COUNTED_PATHS and is_transient_read_failure(error):
                # An input read, output plan or output chunk (its token already verified for the
                # bound machine by the charge above) refused because the provider could not be
                # read, not because anything about the frame changed: recorded so control can
                # tell it from the workload's own failure (ADR 0227; output calls since
                # ADR 0315). The refusal's code is unchanged; over HTTPS it is answered 503
                # (``custody_transient``, ADR 0315) so the runtime treats it as transient.
                mark["read_failure"] = True
                self._note_workload_read_failure(row)
                error.custody_transient = True
            raise
        row = self._row(row["reservation"])
        instances = observation.get("instances") or []

        def verify(machine_id):
            self.jwt.verify(
                token,
                organization_id=self.organization_ids[proposal.selection.salad.organization],
                organization_name=proposal.selection.salad.organization,
                project_name=proposal.selection.salad.project,
                group_id=group,
                group_name=proposal.selection.salad.group,
                machine_id=machine_id,
            )

        if not row["machine"] and not row["allocation_uncertain"] and len(instances) == 1:
            # The container can run, and call, before Salad's API reports its
            # instance as running. A Salad-signed token from the single instance's
            # exact machine proves it runs there, so that instance may be bound;
            # a token from any other machine is refused. Only a group that is
            # deploying or running, with an instance that is not stopping, binds.
            instance = instances[0]
            if observation.get("state") not in {"deploying", "running"} or instance.get(
                "state"
            ) not in PRE_START | {"running"}:
                raise ValueError("workload_rejected")
            candidate = normalized_uuid(instance["machine_id"])
            verify(candidate)
            if self.clock() - row["heartbeat"] >= WORKLOAD_HEARTBEAT_FRESH_SECONDS:
                # ADR 0293: authenticated for this frame and about to be refused on the
                # platform's stale heartbeat (a call that binds is judged once, below).
                self._note_workload_timing(row, path, True)
            if (
                self.clock() >= self._stop_deadline(row)
                or self.clock() - row["heartbeat"] >= WORKLOAD_HEARTBEAT_FRESH_SECONDS
            ):
                raise ValueError("workload_rejected")
            bound = normalized_uuid(instance["instance_id"]) + ":" + candidate
            with self.db:
                changed = self.db.execute(
                    "UPDATE reservations SET allocation=?,machine=? "
                    "WHERE reservation=? AND allocation IS NULL AND machine IS NULL "
                    "AND allocation_uncertain=0 AND recovery=0",
                    (bound, candidate, row["reservation"]),
                ).rowcount
            if changed != 1:
                raise ValueError("workload_rejected")
            row = self._row(row["reservation"])
            allocation, machine = bound, candidate
        elif [i.get("state") for i in instances] != ["running"]:
            # Salad can keep the group "deploying" while its instance already
            # runs; judge the bound instance itself.
            raise ValueError("workload_rejected")
        else:
            verify(machine)
        if (
            not row["machine"]
            or row["allocation_uncertain"]
            or allocation != row["allocation"]
            or machine != row["machine"]
        ):
            raise ValueError("workload_rejected")
        self._note_workload_bound(row)
        mark["bound"] = True
        # ADR 0293: the call is authenticated and bound to this frame; record whether the
        # platform answered it late (served after an unattended listener stretch past the client
        # timeout, or a stale heartbeat it is about to be refused on). Never changes the answer.
        self._note_workload_timing(
            row,
            path,
            True
            if self.clock() - row["heartbeat"] >= WORKLOAD_HEARTBEAT_FRESH_SECONDS
            else self._https_served_late(),
        )
        if self.clock() >= self._stop_deadline(row):
            raise ValueError("workload_rejected")
        if self.clock() - row["heartbeat"] >= WORKLOAD_HEARTBEAT_FRESH_SECONDS:
            error = ValueError("workload_rejected")
            if path == INPUT_PATH:
                # ADR 0315 amendment (stale heartbeat): an input call authenticated and bound to
                # this frame, refused only because the platform's own heartbeat is stale (the
                # deadline was checked above), is counted on the frame and answered 503
                # (``custody_transient``): the read-only input path is retried by the runtime's
                # transient backoff, so a guardian that answered a heartbeat late costs a retry,
                # not the pull. The refusal code and every other path's 401 are unchanged.
                self._note_input_heartbeat_refusal(row)
                error.custody_transient = True
            elif path == BEGIN_ONCE_PATH:
                # ADR 0336 (stale heartbeat): a begin-once whose token verified for this frame's
                # bound machine, whose binding matched and whose stop deadline was checked
                # above, refused only because the platform's controller heartbeat is stale, is
                # answered 503 (``custody_transient``) as the input path is. A 503 grants
                # nothing: ``begun`` is not written, and the runtime's keyed retry (bounded at
                # 90 s) is granted only once a fresh heartbeat lets it through every check
                # again. Its late timing is already recorded above (ADR 0293).
                error.custody_transient = True
            raise error
        if row.get("allocation_pending") and path not in {INPUT_PATH, FAILED_PATH}:
            # ADR 0226 (review B2): while a change of identity is unconfirmed only the read-only
            # input path (and the workload's own failure report) is served. A write fails the
            # change closed at once, so the frame stops as a moved one (``allocation_changed``)
            # and the run is retried as a reallocation, never left with a lone refused write.
            self._flag_write_while_unconfirmed(row)
            raise ValueError("workload_rejected")
        if path == "/v1/workload/input":
            return self._input(row, body)
        if path == FAILED_PATH:
            return self._failed(row, request, body)
        if path == BEGIN_ONCE_PATH:
            # ADR 0336: the bound-frame stale-rate tolerance (ADR 0204/0332) applies here as on
            # a heartbeat: a transient rate-read failure keeps the last good rate only while it
            # is within RATE_STALE_WINDOW_SECONDS, so the call goes on; past it (or on any
            # deterministic failure) ``_budget`` fences the frame and raises a fresh
            # ``rate_unknown``, which stays a definite 401.
            self._budget(row, refresh=True, tolerate=True)
            key = body.get("key")
            if set(body) - {"key"} != {"binding"} or (
                "key" in body
                and (type(key) is not str or not BEGIN_ONCE_KEY_PATTERN.fullmatch(key))
            ):
                raise ValueError("workload_rejected")
            begun_at = self.clock()
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                changed = self.db.execute(
                    "UPDATE reservations SET begun=1,begun_key=?,"
                    f"{_ACCOUNT_FROM_BACKDATE},"
                    "first_running_at=COALESCE(first_running_at,last_unseen_at,"
                    f"{_NO_UNSEEN_BACKDATE}),"
                    f"seen_running_at=COALESCE(seen_running_at,?-{_CAP_START_SHIFT}) "
                    "WHERE operation=? AND begun=0 AND recovery=0",
                    (
                        key,
                        begun_at - self.admission_gap_seconds,
                        begun_at - self.admission_gap_seconds,
                        begun_at - self.admission_gap_seconds,
                        begun_at - self.admission_gap_seconds,
                        begun_at,
                        begun_at,
                        row["operation"],
                    ),
                ).rowcount
                if changed != 1:
                    # ADR 0293: a replay of the same keyed begin-once (its answer was lost to
                    # a client timeout) is answered granted again and changes nothing; any
                    # other second begin (no key, another key, a replacement) stays refused.
                    replay = (
                        key is not None
                        and self.db.execute(
                            "SELECT 1 FROM reservations WHERE operation=? AND begun=1 "
                            "AND recovery=0 AND begun_key=?",
                            (row["operation"], key),
                        ).fetchone()
                    )
                    if not replay:
                        raise ValueError("operation_consumed")
            return dict(
                schema="tessera.begin-once.v1",
                granted=True,
                operation=request["operation"],
                epoch=request["epoch"],
            )
        if path in {OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH}:
            return self._chunked_output(
                path, row, proposal, request, body, final_read=mark if cached else None
            )
        if (
            path != "/v1/workload/output"
            or set(body) != {"binding", "sha256", "output"}
            or not row["begun"]
        ):
            raise ValueError("workload_rejected")
        work = proposal.selection.salad.execution.workload
        if work is not None and not work.legacy_single_output():
            # Multi-file or large outputs only travel through chunked custody.
            raise ValueError("workload_rejected")
        data = encoded(body["output"])
        digest = hashlib.sha256(data).hexdigest()
        if digest != body["sha256"] or len(data) > expected["max_output_bytes"]:
            raise ValueError("output_rejected")
        binding = CustodyBinding(**json.loads(row["binding"]))
        # Durable ticket reservation before byte insertion. A lost response or
        # crash never overwrites/reissues this filename or clears operation begun.
        ticket = self.custody.issue(
            binding,
            name=LEGACY_OUTPUT_NAME,
            checksum=digest,
            size=len(data),
            expires=min(self._stop_deadline(row), self.clock() + 60),
        )
        self.custody.upload(ticket, binding, data)
        self._outputs_complete(row)
        return dict(
            schema="tessera.retained.v1",
            retained=True,
            sha256=digest,
            operation=request["operation"],
            epoch=request["epoch"],
        )

    def _failed(self, row, request, body):
        """The bound workload reports its own failure: closed reason and exit code only.

        Records the stop cause ``workload_failed:<reason>`` and stops at once, so the
        exited container's replacement is never taken for a provider move. Only after
        begin-once; the first stop decision wins (a report after another stop, or with a
        different reason than the recorded one, is refused). Idempotent for a replay."""
        reason, exit_code = body.get("reason"), body.get("exit_code")
        if (
            set(body) != {"binding", "reason", "exit_code"}
            or not row["begun"]
            or reason not in WORKLOAD_FAILURE_REASONS
            or not (exit_code is None or (type(exit_code) is int and -255 <= exit_code <= 255))
        ):
            raise ValueError("workload_rejected")
        self.guardian.fail(row["operation"], reason, exit_code)
        cause = self.guardian.status(row["operation"])["stop_cause"]
        if cause != f"{WORKLOAD_FAILED_REASON}:{reason}":
            raise ValueError("workload_rejected")
        try:
            with self.db:
                self.db.execute(
                    "UPDATE reservations SET workload_failed_at=? "
                    "WHERE reservation=? AND workload_failed_at IS NULL",
                    (self.clock(), row["reservation"]),
                )
        except Exception:  # noqa: BLE001 - a diagnostic write never masks the answer
            self.diagnostic_write_failures += 1
        if self.inputs:
            self.inputs.drop(row["operation"])
        # The stop intent is durable now; the group is stopped on the next guardian poll
        # (within seconds), not forced on this very pass, so the partial upload's last
        # file (the diagnostic) has one call's worth of time to land first.
        return dict(
            schema="tessera.workload-failed.v1",
            operation=request["operation"],
            epoch=request["epoch"],
            recorded=True,
        )

    def _outputs_complete(self, row):
        """Every approved output is durable: stop now, before the exited one-shot
        container can be replaced by a second, unapproved allocation.

        Idempotent and ordered for crash safety: the durable stop intent comes
        first, then the output flag. An interruption after the stop intent still
        stops the job; one before it leaves a state a retried chunk re-completes.
        """
        self._observations.pop(row["reservation"], None)
        self.guardian.complete(row["operation"])
        with self.db:
            self.db.execute(
                "UPDATE reservations SET output=1 WHERE reservation=?", (row["reservation"],)
            )
        if self.inputs:
            self.inputs.drop(row["operation"])
        self.next_poll[row["reservation"]] = 0  # tick on the very next loop

    def _charge_output_request(self, row, proposal, token):
        """Charge one authenticated chunked-output request before any provider read.

        Only a token signed for this reservation's bound group and machine, with
        the exact binding already matched, is charged, so an anonymous caller
        cannot burn a legitimate operation's budget. Refused requests still count.
        """
        if not row["begun"] or not row["machine"] or row["allocation_uncertain"]:
            raise ValueError("workload_rejected")
        salad = proposal.selection.salad
        self.jwt.verify(
            token,
            organization_id=self.organization_ids[salad.organization],
            organization_name=salad.organization,
            project_name=salad.project,
            group_id=row["provider_id"],
            group_name=salad.group,
            machine_id=row["machine"],
        )
        declared = self._declared_outputs(proposal) or []
        budget = output_call_budget({o["name"]: o["max_bytes"] for o in declared})
        with self.db:
            charged = self.db.execute(
                "UPDATE reservations SET output_requests=output_requests+1 "
                "WHERE reservation=? AND output_requests<?",
                (row["reservation"], budget + OUTPUT_REQUEST_SLACK),
            ).rowcount
        if charged != 1:
            raise ValueError("output_request_budget_exhausted")

    def _charge_input_request(self, row, proposal, token):
        """Charge one authenticated staged-input request before any provider read.

        Same identity rule as ``_charge_output_request``: only a token for this
        reservation's bound group and machine, with the binding already matched,
        after begin-once. Refused requests (bad ranges, failed fetches) still count,
        so a workload cannot loop reads into the shared provider key's rate limits.
        """
        if not row["begun"] or not row["machine"] or row["allocation_uncertain"]:
            raise ValueError("workload_rejected")
        salad = proposal.selection.salad
        self.jwt.verify(
            token,
            organization_id=self.organization_ids[salad.organization],
            organization_name=salad.organization,
            project_name=salad.project,
            group_id=row["provider_id"],
            group_name=salad.group,
            machine_id=row["machine"],
        )
        planned = self.inputs.planned_requests(row["operation"]) if self.inputs else 1
        with self.db:
            charged = self.db.execute(
                "UPDATE reservations SET input_requests=input_requests+1 "
                "WHERE reservation=? AND input_requests<?",
                (row["reservation"], 2 * planned + INPUT_REQUEST_SLACK),
            ).rowcount
        if charged != 1:
            raise ValueError("input_request_budget_exhausted")

    def _chunked_output(self, path, row, proposal, request, body, final_read=None):
        """Declared multi-file output custody (ADR 0036 phase 3), workload_v1 only.

        The caller already verified the IMDS identity, binding and deadline. A chunk
        is idempotent per (name, seq); custody enforces the declared names, per-file
        and total caps, chunk geometry, per-chunk and whole-file sha256 and a bounded
        chunk-call budget. Stop on retained output fires only once every declared
        output is complete; a partial upload never extends the stop deadline.
        """
        declared = self._declared_outputs(proposal)
        if (
            declared is None
            or not row["begun"]
            or row["budget_fenced"]
            or row["rate_unknown"]
            or (row["output"] and path != OUTPUT_CHUNK_PATH)
        ):
            raise ValueError("workload_rejected")
        if path == OUTPUT_PLAN_PATH:
            if set(body) != {"binding"}:
                raise ValueError("workload_rejected")
            return dict(
                schema="tessera.output-plan.v1",
                operation=request["operation"],
                epoch=request["epoch"],
                chunk_bytes=OUTPUT_CHUNK_BYTES,
                outputs=declared,
            )
        fields = {"binding", "name", "sha256", "bytes", "seq", "chunk_sha256", "content_base64"}
        content = body.get("content_base64")
        if (
            set(body) != fields
            or type(content) is not str
            or len(content) > (OUTPUT_CHUNK_BYTES + 2) // 3 * 4
        ):
            raise ValueError("workload_rejected")
        try:
            data = base64.b64decode(content.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            raise ValueError("workload_rejected") from None
        if len(data) > OUTPUT_CHUNK_BYTES:
            raise ValueError("workload_rejected")
        binding = CustodyBinding(**json.loads(row["binding"]))
        chunk = dict(
            name=body["name"],
            checksum=body["sha256"],
            size=body["bytes"],
            seq=body["seq"],
            chunk_sha256=body["chunk_sha256"],
            data=data,
        )
        guardian = self.guardian.status(row["operation"])
        if row["output"] or (
            guardian["status"] != "armed" and guardian["reason"] == "output_retained"
        ):
            # Lost final response (or a crash before the output flag): acknowledge an
            # exact replay of a stored chunk. Read-only; nothing reopens and the stop
            # is not delayed. Completion below re-runs idempotently and sets the flag.
            result = self.custody.chunk_ack(binding, **chunk)
        else:
            result = self.custody.put_chunk(binding, expires=self._stop_deadline(row), **chunk)
        if result["outputs_complete"]:
            if final_read is not None:
                # Lane 7: answered from the cache; the step that makes outputs final reads
                # the provider fresh first (a refusal leaves the stored chunk, not complete).
                self._custody_final_read(row, final_read)
            # Durable stop intent first, then close writers; both idempotent, so a
            # retried chunk repairs an interruption between them.
            self._outputs_complete(row)
            self.custody.close_writers(binding)
        return dict(
            schema="tessera.output-chunk.v1",
            operation=request["operation"],
            epoch=request["epoch"],
            name=body["name"],
            seq=body["seq"],
            stored=True,
            **result,
        )


class SafetyHTTPServer(HTTPServer):
    """Bounded single-thread listener; handlers cannot race the guardian owner."""

    def __init__(self, address, service, admin_token, *, context):
        if len(admin_token) < 32:
            raise ValueError("admin_credential_unavailable")
        self.service, self.admin_token = service, admin_token
        self.accepted_at = None
        self.accepted_monotonic = None
        self.accept_vanished = False
        super().__init__(address, SafetyHandler)
        self.timeout = 0.2
        self.socket = context.wrap_socket(
            self.socket, server_side=True, do_handshake_on_connect=False
        )
        # A non-blocking listener: a connection reported ready that is gone by accept (reset,
        # aborted) cannot block the loop thread in accept. Accepted connections are blocking
        # with their own timeout and request alarm (get_request), so only accept changes.
        self.socket.setblocking(False)

    def get_request(self):
        try:
            request, address = super().get_request()
        except (BlockingIOError, InterruptedError, ConnectionAbortedError):
            # Ready at select, gone at accept (EAGAIN, EINTR, ECONNABORTED): no request. The
            # stdlib caller swallows the OSError; serve_pending_request reports it.
            self.accept_vanished = True
            raise
        self.accepted_monotonic = time.monotonic()
        self.dispatched = False
        note = getattr(self.service, "note_connection", None)
        if note is not None:
            note("accepted")
        # Loop freshness is judged at acceptance, before the handshake and body.
        self.accepted_at = self.service.clock()
        request.settimeout(2)
        try:
            # The handshake is part of the header phase: a client trickling handshake bytes
            # never holds the loop thread past HEADER_READ_SECONDS (the per-recv timeout alone
            # would not bound it), so a request stays within its budget from accept.
            with alarm_budget(HEADER_READ_SECONDS):
                request.do_handshake()
        except Exception:
            if note is not None:
                note("handshake_failed")
            request.close()
            raise
        return request, address

    def request_pending(self, wait=0.0):
        """True when a connection is waiting on the listener within ``wait`` seconds."""
        with selectors.DefaultSelector() as selector:
            selector.register(self.socket, selectors.EVENT_READ)
            return bool(selector.select(max(0.0, wait)))

    def serve_pending_request(self):
        """Accept and answer one ready connection with the same handling, refusals and
        request deadline as ``handle_request`` (a failed handshake is closed, never raised).
        False when the connection vanished between the readiness check and accept."""
        self.accept_vanished = False
        self._handle_request_noblock()
        return not self.accept_vanished

    def finish_request(self, request, address):
        # Socket idle timeouts alone permit endless trickling. This process owns
        # its main thread and signals; cap the entire parse/auth/dispatch budget.
        # The clock started at accept: only the headers phase is armed here, and a
        # request extends it (extend_deadline) once its pre-auth check has passed.
        elapsed = time.monotonic() - (self.accepted_monotonic or time.monotonic())
        with alarm_budget(max(0.05, HEADER_READ_SECONDS - elapsed)):
            super().finish_request(request, address)

    def extend_deadline(self, total_seconds):
        """Re-arm the request alarm to ``total_seconds`` after accept (never beyond)."""
        if self.accepted_monotonic is None or signal.getitimer(signal.ITIMER_REAL)[0] == 0:
            return
        left = total_seconds - (time.monotonic() - self.accepted_monotonic)
        signal.setitimer(signal.ITIMER_REAL, max(0.05, left))

    def handle_error(self, request, address):
        pass  # Never emit HTTP/provider exception tracebacks.


class SafetyHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No URL, token, body, claims or raw exception logging.

    def handle_one_request(self):
        """The stdlib's ``handle_one_request`` with its ``TimeoutError`` handling kept, plus the
        ADR 0315 (B4) count: the stdlib catches a timeout (the header alarm, or a read timeout)
        itself and only closes the connection, so it never reaches ``finish_request``. A
        timeout before ``do_POST`` dispatched the request is a header-phase drop."""
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = self.request_version = self.command = ""
                self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return  # an error reply was sent
            method = getattr(self, "do_" + self.command, None)
            if method is None:
                self.send_error(HTTPStatus.NOT_IMPLEMENTED)
                return
            method()
            self.wfile.flush()
        except TimeoutError:
            # A read or write timed out: the connection is discarded, as the stdlib does.
            self.close_connection = True
            note = getattr(self.server.service, "note_connection", None)
            if note is not None and not getattr(self.server, "dispatched", False):
                note("header_alarm_drops")

    def do_POST(self):
        self.server.dispatched = True
        status = 400
        try:
            if (
                self.headers.get("Transfer-Encoding") is not None
                or self.headers.get("Content-Type") != "application/json"
                or len(self.headers.get_all("Content-Length", [])) != 1
                or len(self.headers.get_all("Authorization", [])) != 1
            ):
                raise ValueError("invalid_request")
            length = int(self.headers["Content-Length"])
            cap = OUTPUT_CHUNK_BODY_BYTES if self.path == OUTPUT_CHUNK_PATH else REQUEST_BODY_BYTES
            if not 1 <= length <= cap:
                raise ValueError("invalid_request")
            auth = self.headers["Authorization"]
            if not auth.startswith("Bearer ") or len(auth) > 2048:
                raise ValueError("invalid_auth")
            if self.path != "/v1/admin" and self.path not in WORKLOAD_PATHS:
                raise ValueError("invalid_request")
            # Cheap pre-auth, before any body byte is read or the request deadline
            # is extended: the admin token, or a Salad JWT that parses, is unexpired
            # and verifies against the cached JWKS (no network, no tenant scope; the
            # full scope check still runs after the body).
            status = 401
            if self.path == "/v1/admin":
                if not hmac.compare_digest(auth[7:].encode(), self.server.admin_token):
                    raise ValueError("invalid_auth")
            else:
                precheck = getattr(getattr(self.server.service, "jwt", None), "precheck", None)
                if precheck is not None:
                    try:
                        precheck(auth[7:])
                    except Exception:
                        note = getattr(self.server.service, "note_connection", None)
                        if note is not None:
                            note("identity_precheck_refused")
                        raise
            status = 400
            extend = getattr(self.server, "extend_deadline", None)
            if extend is not None:
                extend(
                    CHUNK_REQUEST_SECONDS
                    if self.path in {OUTPUT_CHUNK_PATH, INPUT_PATH}
                    else REQUEST_SECONDS
                )
            body = strict_json(self._read_body(length))
            if type(body) is not dict:
                raise ValueError("invalid_request")
            if self.path == "/v1/admin":
                status = 401
                if not hmac.compare_digest(auth[7:].encode(), self.server.admin_token):
                    raise ValueError("invalid_auth")
                # No acceptance stamp is never the lenient direct-call default: NaN
                # fails the loop-freshness check (guardian_loop_unready) while still
                # letting cancel/status/import, which need no fresh loop, proceed.
                accepted = getattr(self.server, "accepted_at", None)
                result = self.server.service.admin(
                    body, accepted_at=float("nan") if accepted is None else accepted
                )
            elif self.path in WORKLOAD_PATHS:
                status = 401
                result = self.server.service.workload(
                    self.path, body, auth[7:], accepted_at=self.server.accepted_at
                )
            else:
                raise ValueError("invalid_request")
            done = (
                getattr(self.server.service, "workload_reply_done", None)
                if self.path in WORKLOAD_PATHS
                else None
            )
            try:
                self._reply(200, result)
            except Exception:
                if done is not None:
                    if self.path == INPUT_PATH or self.path in OUTPUT_CALL_PATHS:
                        done(False, path=self.path)
                    else:
                        done(False)
                if self.path == INPUT_PATH:
                    # Cut off on the wire (timeout, reset or the request alarm): the
                    # workload retries the range, so the bytes never count as served.
                    self.server.service.input_reply_failed(body, result)
                # Nothing more is written to a connection that failed mid-reply.
                self.close_connection = True
                return
            if done is not None:
                done(True)
        except Exception as error:
            log_unclosed_refusal(error, "https")
            self._reply(custody_refusal_status(error, status), {"error": "request_rejected"})

    def _read_body(self, length):
        """Read exactly ``length`` bytes under one wall-clock deadline.

        A per-recv socket timeout lets a client trickle bytes and stall the shared
        guardian loop; this bounds the whole body to ``body_read_seconds(length)``,
        i.e. the documented 1.5 Mbit/s floor rate plus a one second grace.
        """
        deadline = time.monotonic() + body_read_seconds(length)
        chunks, remaining = [], length
        while remaining:
            left = deadline - time.monotonic()
            if left <= 0:
                self.close_connection = True
                raise ValueError("invalid_request")
            self.connection.settimeout(min(left, 2))
            piece = self.rfile.read1(min(remaining, 65536))
            if not piece:
                raise ValueError("invalid_request")
            chunks.append(piece)
            remaining -= len(piece)
        return b"".join(chunks)

    def _reply(self, status, value):
        raw = encoded(value)
        try:
            # _read_body leaves a short per-recv timeout behind; sending needs its own.
            self.connection.settimeout(2)
        except (AttributeError, OSError):
            pass
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.send_header(WORKLOAD_REASONS_HEADER, WORKLOAD_REASONS_HEADER_VALUE)  # ADR 0317
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()


# Closed ``detail`` of a failed admin HTTPS exchange (ServiceUnavailable). Only these classes of
# failure are told apart; never the exception text, the URL, a header or a body.
SERVICE_UNAVAILABLE_DETAILS = frozenset(
    {
        "timeout",  # connect or read timed out (socket timeout or the caller's wall bound)
        "reset",  # the peer closed or reset the connection mid-exchange
        "connect",  # the connection could not be made (refused, unreachable, other OSError)
        "tls",  # the TLS handshake or record layer failed
        "protocol",  # the HTTP response was malformed (status line, headers, short body)
        "malformed_response",  # the 200 body was not strict JSON
        "non_200",  # the service answered with another HTTP status
        "oversize",  # the reply exceeded its byte cap
        "identity_mismatch",  # the pinned service certificate did not match
        "other",  # anything else
    }
)
# The details a caller may treat as transient (the next exchange may well succeed).
TRANSIENT_SERVICE_DETAILS = frozenset(
    {"timeout", "reset", "connect", "protocol", "malformed_response"}
)


class ServiceUnavailable(ValueError):
    """The admin HTTPS exchange failed. ``str(error)`` stays ``service_unavailable``; the
    closed ``detail`` (SERVICE_UNAVAILABLE_DETAILS) says how, without any text."""

    def __init__(self, detail):
        super().__init__("service_unavailable")
        self.detail = detail if detail in SERVICE_UNAVAILABLE_DETAILS else "other"


def _exchange_failure(error):
    """Closed detail of an exchange failure (class only; never its message)."""
    if isinstance(error, TimeoutError):  # socket.timeout and the SIGALRM wall bound
        return "timeout"
    if isinstance(error, ssl.SSLError):
        return "tls"
    if isinstance(error, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        return "reset"
    if isinstance(error, (http.client.RemoteDisconnected, http.client.IncompleteRead)):
        return "reset"
    if isinstance(error, OSError):
        return "connect"
    if isinstance(error, http.client.HTTPException):
        return "protocol"
    if isinstance(error, ValueError):
        return "malformed_response"
    return "other"


class SafetyHTTPSClient:
    def __init__(self, host, port, *, token_file, ca_file, certificate_sha256):
        self.host, self.port, self.token_file = host, port, token_file
        self.context = ssl.create_default_context(cafile=ca_file)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.pin = certificate_sha256

    def exchange(self, body, cap=131072):
        token = private_read(self.token_file, 256).strip()
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=10, context=self.context
        )
        try:
            connection.connect()
            if (
                hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest()
                != self.pin
            ):
                raise ServiceUnavailable("identity_mismatch")
            connection.request(
                "POST",
                "/v1/admin",
                encoded(body),
                {
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token.decode("ascii"),
                },
            )
            response = connection.getresponse()
            raw = response.read(cap + 1)
            if response.status != 200:
                raise ServiceUnavailable("non_200")
            if len(raw) > cap:
                raise ServiceUnavailable("oversize")
            return strict_json(raw)
        except ServiceUnavailable:
            raise
        except Exception as error:
            # Still a ValueError("service_unavailable") for every caller, but with a closed
            # detail: a read timeout (the guardian busy on its own provider read) is told
            # apart from a pin mismatch or a refusal, so a live check can retry it.
            raise ServiceUnavailable(_exchange_failure(error)) from None
        finally:
            connection.close()


HEALTH_NAME = "salad-guardian"
HEALTH_INTERVAL_SECONDS = 5.0


class GuardianHealth:
    """Optional health file (the executor's shape, ``tessera.service-health.v1``).

    ``tick`` is called once per serve pass and writes at most once per ``interval`` seconds. A
    failed write is reported as a closed line and never stops the guardian.
    """

    def __init__(
        self, path, *, interval=HEALTH_INTERVAL_SECONDS, wall=time.time, tick=time.monotonic
    ):
        self.path, self.interval, self.wall, self.monotonic = Path(path), interval, wall, tick
        self.started_at = wall()
        self.loops = 0
        self.last_loop_at = self.started_at
        self.consecutive_errors = 0
        self.last_error_class = None
        # A closed startup alert (``unsafe_socket``); written only when set, so the running
        # document keeps its shape.
        self.alert = None
        self._last_write = None
        # ADR 0238: the service's pass-time metrics (``SaladSafetyService.pass_metrics``).
        self.passes = None
        # ADR 0305: the tunables report (value in force, source, finding); written only when
        # a tunables file is configured, so the document otherwise keeps its shape.
        self.tunables = None
        # v0.150.0: the service's Salad call counts (``SaladSafetyService.salad_calls``).
        self.calls = None
        self._calls_source = None

    def write(self, state):
        self._last_write = self.monotonic()
        if self._calls_source is not None:
            # Built only when a document is written, not on every pass.
            try:
                self.calls = self._calls_source()
            except Exception:  # noqa: BLE001 - a health file never stops the guardian
                pass
        document = {
            "schema": HEALTH_SCHEMA,
            "name": HEALTH_NAME,
            "pid": os.getpid(),
            "state": state,
            "started_at": self.started_at,
            "last_loop_at": self.last_loop_at,
            "loops": self.loops,
            "consecutive_errors": self.consecutive_errors,
            "last_error_class": self.last_error_class,
            # ADR 0238: pass time and the admitted gap; passes over it are findings.
            **({} if self.passes is None else {"guardian_passes": self.passes}),
            **({} if self.calls is None else {"salad_calls": self.calls}),
        }
        if self.alert is not None:
            document["alert"] = self.alert
        if self.tunables is not None:
            document["tunables"] = dict(self.tunables)
        try:
            write_health(self.path, document)
        except Exception:  # noqa: BLE001 - a health file never stops the guardian
            print('{"service":"salad-guardian","action":"health_write_failed"}', file=sys.stderr)

    def tick(self, passes=None, calls=None):
        """``calls``: the ``salad_calls`` block, or a callable that builds it (called only
        when this tick writes the file)."""
        if callable(calls):
            self._calls_source = calls
        elif calls is not None:
            self.calls = calls
        self.loops += 1
        self.last_loop_at = self.wall()
        if passes is not None:
            over = self.passes is not None and any(
                passes.get(key, 0) > self.passes.get(key, 0)
                for key in ("passes_over_gap", "frame_ticks_over_bound")
            )
            self.passes = dict(passes)
            if over:
                # A finding is written at once, not at the next interval.
                self.write("running")
                return
        if self._last_write is None or self.monotonic() - self._last_write >= self.interval:
            self.write("running")

    def stop(self, error=None):
        if error is not None:
            self.consecutive_errors += 1
            self.last_error_class = type(error).__name__
        self.write("stopped")


def _serve_unix_connection(service, connection, proxy_uid):
    """Answer one admin frame on an accepted unix connection (the caller closes it)."""
    try:
        # Loop freshness is judged here, before the frame read and work.
        accepted_at = service.clock()
        _, uid, _ = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != proxy_uid:
            raise ValueError("proxy_identity_rejected")
        raw = read_admin_frame(connection)
        # Same whole-request budget as the HTTPS admin channel.
        with alarm_budget(UNIX_ADMIN_BUDGET_SECONDS):
            reply = service.admin(strict_json(raw), accepted_at=accepted_at)
    except Exception as error:
        # Trusted local peer only: a closed code, never free text.
        log_unclosed_refusal(error, "admin")
        reply = {"error": "request_rejected", "code": refusal_code(error)}
    try:
        connection.sendall(encoded(reply) + b"\n")
    except OSError:
        # A departed client must never stop the guardian loop.
        pass


def drain_unix_ipc(service, unix_listener, proxy_uid, prepare=None):
    """ADR 0238: answer every pending unix admin call the pass's IPC budget admits.

    Runs on the loop thread only, between frames of a pass (``prepare`` given) and after it.
    ``prepare`` runs once before the first call served here; the loop tick is stamped before
    each call, since the loop is live and between frames. Returns the number served."""
    served = 0
    # A service without the ADR 0238 hooks (a minimal stand-in) keeps the old one call per pass.
    may_start = getattr(service, "ipc_may_start", None)
    clock = getattr(service, "clock", time.monotonic)
    while may_start() if may_start is not None else served == 0:
        try:
            connection, _ = unix_listener.accept()
        except (TimeoutError, BlockingIOError):
            break
        with connection:
            if served == 0 and prepare is not None:
                try:
                    prepare()
                except Exception as error:  # noqa: BLE001 - the call is then refused, not lost
                    log_unclosed_refusal(error, "admin")
            started = clock()
            if may_start is not None:
                service.mark_loop_live()
            _serve_unix_connection(service, connection, proxy_uid)
            if may_start is not None:
                service.note_ipc(clock() - started)
        served += 1
    return served


def drain_https(service, server, prepare=None, wait=0.0, unix=None):
    """Answer every pending HTTPS request the pass's budget admits (https_may_start).

    Runs on the loop thread only, between frames of a pass (``prepare`` given) and after it.
    Each request keeps the server's own handling: TLS, authentication, refusals and the request
    alarm from accept. Only the first readiness check may wait (``wait``, the idle pacing of the
    old ``handle_request``); later ones never block, so an idle listener costs no loop time.
    ``prepare`` runs once before the first request served here, and the loop tick is stamped
    before each request, since the loop is live and between frames. ``unix`` (the unix IPC
    drain) runs after every request served here, so pending heartbeats are answered between
    back-to-back HTTPS requests on the unix share HTTPS cannot spend (``ipc_may_start``), never
    held back until the drain ends. Returns the number of HTTPS requests served."""
    served = 0
    clock = getattr(service, "clock", time.monotonic)
    # ADR 0293: the drain is attended listener time; only the stretch before it can be late.
    begin = getattr(service, "begin_https_drain", None)
    end = getattr(service, "end_https_drain", None)
    served_one = getattr(service, "note_https_request_served", None)
    if begin is not None:
        begin()
    try:
        while service.https_may_start():
            if not server.request_pending(wait if served == 0 else 0.0):
                break
            if served == 0 and prepare is not None:
                try:
                    prepare()
                except Exception as error:  # noqa: BLE001 - the request is refused, not lost
                    log_unclosed_refusal(error, "https")
            started = clock()
            service.mark_loop_live()
            try:
                answered = server.serve_pending_request()
            finally:
                service.note_https(clock() - started)
                if served_one is not None:
                    served_one()  # ADR 0293: only a drain's first request can be late
            if answered is False:
                break  # The ready connection was gone by accept: nothing is pending.
            served += 1
            if unix is not None:
                try:
                    unix()
                except Exception as error:  # noqa: BLE001 - IPC never ends the HTTPS drain
                    log_unclosed_refusal(error, "admin")
    finally:
        if end is not None:
            end()
    return served


def serve(
    service,
    server,
    *,
    shutdown=lambda: False,
    unix_listener=None,
    proxy_uid=None,
    health=None,
    tunables=None,
):
    hooks = hasattr(service, "ipc_may_start")
    # HTTPS is drained like unix IPC only for a server that can poll without blocking and a
    # service that budgets it; anything else keeps the old one ``handle_request`` per pass.
    https = (
        hooks
        and hasattr(service, "https_may_start")
        and callable(getattr(server, "request_pending", None))
        and callable(getattr(server, "serve_pending_request", None))
    )
    if hooks and (unix_listener is not None or https):

        def between_frames(prepare):
            # Between frames of a pass (ADR 0238): heartbeats and ready first, then pending
            # HTTPS requests (workload custody, HTTPS admin), so neither waits for the pass end.
            # ``prepare`` (the aggregate cap) runs once, before whichever call is served first.
            ran = []

            def once():
                if not ran:
                    ran.append(True)
                    prepare()

            if unix_listener is not None:
                drain_unix_ipc(service, unix_listener, proxy_uid, once)
            if https:
                drain_https(
                    service,
                    server,
                    once,
                    unix=None
                    if unix_listener is None
                    else lambda: drain_unix_ipc(service, unix_listener, proxy_uid, once),
                )

        service.ipc_drain = between_frames
    metrics = getattr(service, "pass_metrics", None)
    calls = getattr(service, "salad_calls", None)
    # The kept-open Salad connection belongs to this (the loop) thread from before the first
    # pass, not to whichever thread happens to send first (ADR 0326).
    bind = getattr(getattr(service, "provider_session", None), "bind", None)
    if callable(bind):
        bind()
    try:
        while not shutdown():
            service.loop()
            if tunables is not None:
                # ADR 0305: size and time each pass; a re-read only on change.
                if tunables.poll(service) and health is not None:
                    health.tunables = tunables.report()
                    health.write("running")  # a change or a finding is written at once
            if health is not None:
                health.tick(None if metrics is None else metrics(), calls)
            if unix_listener is not None:
                drain_unix_ipc(service, unix_listener, proxy_uid)
            if https:
                drain_https(
                    service,
                    server,
                    wait=server.timeout,
                    unix=None
                    if unix_listener is None
                    else lambda: drain_unix_ipc(service, unix_listener, proxy_uid),
                )
            else:
                server.handle_request()
    finally:
        if hooks:
            service.ipc_drain = None


# The closed set of configuration keys: key -> kind. A key outside this table, a missing required
# key or a value of the wrong type refuses the whole file, so a misspelt setting can never be
# silently ignored (a typo in ``total_cap_cents`` must not remove the aggregate cap).
GUARDIAN_CONFIG_REQUIRED = {
    "state_directory": "path",
    "credential_directory": "path",
    "credential_reference": "text",
    "credential_version": "int",
    "organization_ids": "organizations",
    "destination": "text",
    "listen_host": "text",
    "listen_port": "port",
    "tls_certificate": "path",
    "tls_key": "path",
    "admin_token_file": "path",
}
GUARDIAN_CONFIG_OPTIONAL = {
    "total_cap_cents": "int",
    "allocation_deadline_seconds": "int",
    "provisioning_deadline_seconds": "int",
    # ADR 0299: 300..3600, default DEFAULT_FIRST_CALL_SECONDS; null turns it off.
    "first_call_deadline_seconds": "int",
    "control_origin": "text",
    "max_open_billable_frames": "int",
    "max_prestart_rebinds": "int",
    "prestart_read_deadline_seconds": "number",
    # ADR 0238: liveness clocks; each defaults to (and may not be below) the admitted pass gap.
    "heartbeat_silence_seconds": "number",
    "missed_poll_seconds": "number",
    # ADR 0242: 0..600, default DEFAULT_RESTART_RESUME_SECONDS; 0 makes every restart stop-only.
    "restart_resume_seconds": "int",
    "unix_socket": "path",
    "proxy_uid": "uid",
    # Several guardians on one Salad organization: this guardian's unique label (see
    # validate_service_parameters). Absent or null: today's single unlabelled guardian.
    "group_label": "text",
    # ADR 0305: optional private JSON file of hot settings (GUARDIAN_TUNABLES); absent or null:
    # no file is read and nothing is hot.
    "tunables_file": "path",
    # v0.150.0: the guardian's own Salad requests a minute (30..220, default 150).
    "salad_requests_per_minute": "int",
    # v0.150.0 lane 7: 0..30 seconds, default 0 (off: every custody call reads fresh).
    "custody_observation_max_age_seconds": "number",
    # ADR 0349: 1..8, default 1 (frames are read one after the other); above four frames only.
    "frame_read_concurrency": "int",
}
# Optional keys whose JSON null means "not set" (the service accepted null for these).
GUARDIAN_CONFIG_NULLABLE = frozenset(
    {
        "total_cap_cents",
        "provisioning_deadline_seconds",
        "first_call_deadline_seconds",
        "control_origin",
        "unix_socket",
        "group_label",
        "tunables_file",
    }
)


class GuardianConfigRefused(ValueError):
    """The operator's own configuration (arguments, config file, files it names) is refused.
    The message is closed and names a key or a check, never a value."""


def _config_value_ok(kind, value):
    if kind in {"path", "text"}:
        return type(value) is str and 0 < len(value) <= 4096 and "\x00" not in value
    if kind == "int":
        return type(value) is int
    if kind == "uid":
        return type(value) is int and value >= 0
    if kind == "port":
        return type(value) is int and 1 <= value <= 65535
    if kind == "number":
        return type(value) in {int, float}
    if kind == "organizations":
        return (
            type(value) is dict
            and bool(value)
            and all(type(k) is str and type(v) is str and k and v for k, v in value.items())
        )
    return False


def validate_guardian_config(cfg):
    """Validate a parsed guardian configuration; return the SaladSafetyService keyword arguments.

    Raises ValueError naming the key (never its value). Pure: no file is touched.
    """
    if type(cfg) is not dict:
        raise ValueError("config_not_an_object")
    known = {**GUARDIAN_CONFIG_REQUIRED, **GUARDIAN_CONFIG_OPTIONAL}
    for key in sorted(cfg, key=str):
        if key not in known:
            raise ValueError("unknown_config_key: " + str(key)[:64])
    for key in GUARDIAN_CONFIG_REQUIRED:
        if key not in cfg:
            raise ValueError("missing_config_key: " + key)
    for key, kind in known.items():
        if key not in cfg or (cfg[key] is None and key in GUARDIAN_CONFIG_NULLABLE):
            continue
        if not _config_value_ok(kind, cfg[key]):
            raise ValueError("invalid_config_value: " + key)
    if not 1 <= cfg["credential_version"] <= 2**31 - 1:
        raise ValueError("invalid_config_value: credential_version")
    try:
        PrivateFileSecretResolver._name(cfg["credential_reference"])
    except Exception:
        raise ValueError("invalid_config_value: credential_reference") from None
    if cfg.get("control_origin"):
        try:
            _origin(cfg["control_origin"])
        except Exception:
            raise ValueError("invalid_config_value: control_origin") from None
    if bool(cfg.get("unix_socket")) != (cfg.get("proxy_uid") is not None):
        raise ValueError("invalid_config_value: unix_socket_and_proxy_uid_go_together")
    params = {
        "allocation_deadline_seconds": cfg.get(
            "allocation_deadline_seconds", DEFAULT_ALLOCATION_SECONDS
        ),
        "provisioning_deadline_seconds": cfg.get("provisioning_deadline_seconds"),
        "max_open_billable_frames": cfg.get("max_open_billable_frames", 1),
        "total_cap_cents": cfg.get("total_cap_cents"),
        "max_prestart_rebinds": cfg.get("max_prestart_rebinds", 3),
        "prestart_read_deadline_seconds": cfg.get(
            "prestart_read_deadline_seconds", DEFAULT_PRESTART_READ_DEADLINE_SECONDS
        ),
        "heartbeat_silence_seconds": cfg.get("heartbeat_silence_seconds"),
        "missed_poll_seconds": cfg.get("missed_poll_seconds"),
        "restart_resume_seconds": cfg.get("restart_resume_seconds", DEFAULT_RESTART_RESUME_SECONDS),
        "first_call_deadline_seconds": cfg.get(
            "first_call_deadline_seconds", DEFAULT_FIRST_CALL_SECONDS
        ),
    }
    if cfg.get("salad_requests_per_minute") is not None:
        params["salad_requests_per_minute"] = cfg["salad_requests_per_minute"]
    if "frame_read_concurrency" in cfg:
        params["frame_read_concurrency"] = cfg["frame_read_concurrency"]
    if cfg.get("group_label") is not None:
        # Passed only when set, so an unlabelled config builds exactly today's service.
        params["group_label"] = cfg["group_label"]
    if "custody_observation_max_age_seconds" in cfg:
        # Passed only when set, so a config without it builds exactly today's service.
        params["custody_observation_max_age_seconds"] = cfg["custody_observation_max_age_seconds"]
    try:
        validate_service_parameters(**params)
    except ValueError as error:
        # The setting's own closed message ("invalid_total_cap", ...), never its value.
        raise ValueError(str(error)) from None
    return params


# ADR 0305: the closed set of settings a running guardian re-reads from its tunables file. Only
# a setting that adds an earlier stop may be here; never a cap, a frame count, a width or a
# credential (those need a restart).
GUARDIAN_TUNABLES = frozenset({"first_call_deadline_seconds"})
TUNABLES_FILE_CAP = 4096


def validate_guardian_tunables(doc):
    """Validate a parsed tunables document; return the settings it names (a subset of
    GUARDIAN_TUNABLES). Raises ValueError with a closed message naming a key, never a value.
    The startup check (``--check-config``) and the reload use this one validator."""
    if type(doc) is not dict:
        raise ValueError("tunables_not_an_object")
    for key in sorted(doc, key=str):
        if key not in GUARDIAN_TUNABLES:
            raise ValueError("unknown_tunables_key: " + str(key)[:64])
    settings = dict(doc)
    if "first_call_deadline_seconds" in settings:
        validate_service_parameters(
            first_call_deadline_seconds=settings["first_call_deadline_seconds"]
        )
    return settings


def read_guardian_tunables(path):
    """Read (private mode and owner, as the config) and validate a tunables file."""
    try:
        doc = strict_json(private_read(path, TUNABLES_FILE_CAP))
    except (ValueError, OSError):
        raise ValueError("tunables_file_unreadable_or_not_strict_json") from None
    return validate_guardian_tunables(doc)


def _tunables_signature(path):
    info = os.stat(path)
    return (info.st_size, info.st_mtime_ns, info.st_ino)


class GuardianTunables:
    """ADR 0305: the running guardian's view of its tunables file.

    ``poll`` stats the file once per serve pass and re-reads it only when its size, time or
    inode changed, through ``read_guardian_tunables``. A valid file is applied (a setting the
    file leaves out falls back to the config's value); an invalid or missing file keeps the
    last good value and records a closed finding. It never raises."""

    def __init__(self, path, config_first_call, *, wall=time.time):
        self.path, self.wall = Path(path), wall
        self.config_first_call = config_first_call
        self.signature = None
        self.first_call = config_first_call
        self.source = "config"
        self.finding = None
        self.loaded_at = None

    def report(self):
        return {
            "first_call_deadline_seconds": self.first_call,
            "first_call_deadline_source": self.source,
            "file_finding": self.finding,
            "loaded_at": self.loaded_at,
        }

    def poll(self, service):
        """Returns True when the value in force, its source or the finding changed."""
        before = (self.first_call, self.source, self.finding)
        try:
            signature = _tunables_signature(self.path)
        except OSError:
            signature = None
        if signature is not None and signature == self.signature:
            return False
        self.signature = signature
        try:
            if signature is None:
                raise ValueError("tunables_file_unreadable_or_not_strict_json")
            settings = read_guardian_tunables(self.path)
            if "first_call_deadline_seconds" in settings:
                value, source = settings["first_call_deadline_seconds"], "tunables_file"
            else:
                value, source = self.config_first_call, "config"
            changed = service.set_first_call_deadline(value)
        except ValueError as error:
            self.finding = str(error).split(":")[0][:64] or "tunables_refused"
        except Exception as error:  # noqa: BLE001 - a reload never stops the guardian
            self.finding = "tunables_check_failed: " + type(error).__name__
        else:
            self.first_call, self.source, self.finding = value, source, None
            self.loaded_at = self.wall()
            if changed:
                print(
                    json.dumps(
                        {
                            "service": "salad-guardian",
                            "action": "tunables_applied",
                            "first_call_deadline_seconds": value,
                            "source": source,
                        },
                        sort_keys=True,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
        if self.finding is not None and self.finding != before[2]:
            print(
                json.dumps(
                    {
                        "service": "salad-guardian",
                        "action": "tunables_refused",
                        "finding": self.finding,
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
                flush=True,
            )
        service.tunables_report = self.report()
        return (self.first_call, self.source, self.finding) != before


def _check_state_directory(path):
    """The directory rules of ``private_database``, without creating or opening any state."""
    path = Path(path).absolute()
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError("unsafe_state_path")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("state_directory_not_private")


def _check_socket_directory(socket_path):
    if not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("linux_peer_credentials_required")
    info = Path(socket_path).parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("unsafe_socket")


class UnsafeSocket(ValueError):
    """The configured unix socket path is refused at startup (``unsafe_socket``). ``detail`` is
    closed (UNSAFE_SOCKET_DETAILS); ``config_refused`` says whether the operator must fix the
    path (exit 2: not a socket, another owner, an unsafe directory) or a restart may succeed
    (exit 1: a live peer still holds it, or the probe itself failed)."""

    def __init__(self, detail):
        super().__init__("unsafe_socket")
        self.detail = detail if detail in UNSAFE_SOCKET_DETAILS else "probe_failed"
        self.config_refused = self.detail in UNSAFE_SOCKET_CONFIG_DETAILS


UNSAFE_SOCKET_CONFIG_DETAILS = frozenset({"not_a_socket", "foreign_owner", "unsafe_directory"})
UNSAFE_SOCKET_DETAILS = UNSAFE_SOCKET_CONFIG_DETAILS | {"live_peer", "probe_failed"}
STALE_SOCKET_PROBE_SECONDS = 1.0


def clear_stale_socket(socket_path):
    """Before binding: remove a socket left by a crash, refuse anything else (ADR 0242).

    Nothing at the path: nothing to do. A socket (lstat, never following a link) owned by this
    uid, in the private directory ``_check_socket_directory`` accepts, whose connect() is
    refused (ECONNREFUSED: no process listens) is stale and is unlinked; it returns True.
    Any other state raises UnsafeSocket: not a socket (a file, a directory, a symlink),
    another owner, a live peer that accepts, or any other error of the probe."""
    path = Path(socket_path)
    try:
        _check_socket_directory(path)
    except (ValueError, OSError):
        raise UnsafeSocket("unsafe_directory") from None
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        raise UnsafeSocket("probe_failed") from None
    if not stat.S_ISSOCK(before.st_mode):
        raise UnsafeSocket("not_a_socket")
    if before.st_uid != os.getuid():
        raise UnsafeSocket("foreign_owner")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(STALE_SOCKET_PROBE_SECONDS)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            pass  # no listener: stale
        except OSError:
            raise UnsafeSocket("probe_failed") from None
        else:
            raise UnsafeSocket("live_peer")
    finally:
        probe.close()
    try:
        after = os.lstat(path)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise UnsafeSocket("probe_failed")
        os.unlink(path)
    except UnsafeSocket:
        raise
    except OSError:
        raise UnsafeSocket("probe_failed") from None
    return True


def _socket_refused_line(error):
    """The closed alert line an operator's journal shows for a refused socket."""
    print(
        json.dumps(
            {
                "service": "salad-guardian",
                "action": "startup_refused",
                "reason": "unsafe_socket",
                "detail": error.detail,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
        flush=True,
    )


def prepare_guardian_startup(config_path):
    """Everything startup checks about the operator's configuration, without any effect.

    Reads and validates the config file, then runs the non-secret checks on what it names:
    private mode/owner of the TLS key and the admin token (never read), the certificate file,
    the state and credential directories and the unix-socket directory. Nothing is created,
    bound or fetched. Returns (cfg, service keyword arguments, resolver); the caller owns the
    resolver (an open directory descriptor). Raises GuardianConfigRefused.
    """
    try:
        cfg = strict_json(private_read(config_path, 16384))
    except (ValueError, OSError):
        raise GuardianConfigRefused("config_file_unreadable_or_not_strict_json") from None
    try:
        params = validate_guardian_config(cfg)
    except ValueError as error:
        raise GuardianConfigRefused(str(error)) from None
    if cfg.get("tunables_file"):
        # ADR 0305: the operator named a tunables file; startup refuses one it cannot use. A
        # setting the file names replaces the config's value from the first pass.
        try:
            tunables = read_guardian_tunables(cfg["tunables_file"])
        except ValueError as error:
            raise GuardianConfigRefused("tunables_file_refused: " + str(error)) from None
        if "first_call_deadline_seconds" in tunables:
            params["first_call_deadline_seconds"] = tunables["first_call_deadline_seconds"]
    try:
        configured_preference()  # ADR 0229: a typo in the address-family knob refuses startup
    except OSError as error:
        raise GuardianConfigRefused(str(error)) from None
    resolver = None
    try:
        try:
            resolver = PrivateFileSecretResolver(cfg["credential_directory"])
        except (ValueError, OSError):
            raise GuardianConfigRefused("credential_directory_unusable") from None
        for key, check in (
            ("state_directory", _check_state_directory),
            ("tls_key", private_file_check),
            ("admin_token_file", lambda path: private_file_check(path, 256)),
            ("tls_certificate", lambda path: Path(path).stat()),
        ):
            try:
                check(cfg[key])
            except (ValueError, OSError):
                raise GuardianConfigRefused("unusable_config_path: " + key) from None
        if cfg.get("unix_socket"):
            try:
                _check_socket_directory(cfg["unix_socket"])
            except (ValueError, OSError):
                raise GuardianConfigRefused("unusable_config_path: unix_socket") from None
    except BaseException:
        if resolver is not None:
            resolver.close()
        raise
    return cfg, params, resolver


def guardian_request_ledger(cfg, params):
    """The request count shared with the executor's live checks (ADR 0349), or None: a guardian
    of at most four frames, or one without a unix socket, keeps only its own limiter."""
    if params["max_open_billable_frames"] <= UNSHARED_BUDGET_WIDTH_MAX:
        return None
    return RequestLedger(ledger_path(cfg["unix_socket"])) if cfg.get("unix_socket") else None


def _refused(error):
    print(str(error), file=sys.stderr)
    print('{"state":"unavailable","reason":"config_refused"}')
    return CONFIG_REFUSED


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--config")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--health-file")
    args = parser.parse_args(argv)
    if args.check_config:
        if not args.config:
            print("config_required", file=sys.stderr)
            return CONFIG_REFUSED
        try:
            cfg, params, resolver = prepare_guardian_startup(args.config)
        except GuardianConfigRefused as error:
            print(str(error), file=sys.stderr)
            return CONFIG_REFUSED
        except Exception as error:  # noqa: BLE001 - the check itself failed; class only
            print("check_failed: " + type(error).__name__, file=sys.stderr)
            return RUNTIME_FAILURE
        resolver.close()
        print(
            json.dumps(
                {
                    "schema": CONFIG_CHECK_SCHEMA,
                    "program": "salad-guardian",
                    "status": "ok",
                    "widths": {"max_open_billable_frames": params["max_open_billable_frames"]},
                    **request_budget_report(
                        cfg.get("unix_socket"), params["max_open_billable_frames"]
                    ),
                    # Compared across several guardians by deploy-check: unique labels and a
                    # summed total cap within the program budget.
                    "guardian": {
                        "group_label": params.get("group_label"),
                        "total_cap_cents": params["total_cap_cents"],
                        # ADR 0305: only with a tunables file; the value the guardian would start
                        # with, after the file.
                        **(
                            {"first_call_deadline_seconds": params["first_call_deadline_seconds"]}
                            if cfg.get("tunables_file")
                            else {}
                        ),
                    },
                    "notes": [
                        "jwks_not_fetched",
                        "key_and_token_contents_not_read",
                        "state_not_opened",
                        "listener_not_bound",
                    ],
                },
                separators=(",", ":"),
            )
        )
        return OK
    if not args.run:
        print('{"state":"disabled","effects":0}')
        return OK
    if not args.config:
        return CONFIG_REFUSED
    service = resolver = health = None
    failure = None
    try:
        try:
            cfg, params, resolver = prepare_guardian_startup(args.config)
        except GuardianConfigRefused as error:
            return _refused(error)
        jwt = SaladWorkloadJWT()
        with alarm_budget(2):
            jwt.refresh()  # Explicit run only; fixed public JWKS, never provider effect.
        # A database briefly locked at startup (a reader, a backup) is retried with backoff;
        # every other failure still refuses at once.
        service = open_with_retry(
            lambda: SaladSafetyService(
                cfg["state_directory"],
                organization_ids=cfg["organization_ids"],
                resolver=resolver,
                reference=cfg["credential_reference"],
                version=cfg["credential_version"],
                destination=cfg["destination"],
                verifier=jwt,
                control_origin=cfg.get("control_origin"),
                request_ledger=guardian_request_ledger(cfg, params),
                **params,
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        try:
            context.load_cert_chain(cfg["tls_certificate"], cfg["tls_key"])
        except (ssl.SSLError, OSError):
            return _refused(GuardianConfigRefused("unusable_config_path: tls_certificate_or_key"))
        token = private_read(cfg["admin_token_file"], 256).strip()
        server = SafetyHTTPServer(
            (cfg["listen_host"], cfg["listen_port"]), service, token, context=context
        )
        listener = None
        if cfg.get("unix_socket"):
            socket_path = Path(cfg["unix_socket"])
            # A stale socket left by a crash (no live peer) is removed; anything else at the
            # path refuses with ``unsafe_socket`` (exit 2 when the operator must fix the path,
            # 1 when a live peer may yet let go of it). The guardian lock is already held.
            if clear_stale_socket(socket_path):
                print(
                    '{"service":"salad-guardian","action":"stale_socket_removed"}',
                    file=sys.stderr,
                    flush=True,
                )
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(socket_path))
            os.chmod(socket_path, 0o600)
            listener.listen(8)
            listener.settimeout(0.01)
        tunables = None
        if cfg.get("tunables_file"):
            # ADR 0305: the config's own value is what a file without the key falls back to.
            tunables = GuardianTunables(
                cfg["tunables_file"],
                validate_guardian_config(cfg)["first_call_deadline_seconds"],
            )
            tunables.poll(service)
        if args.health_file:
            health = GuardianHealth(args.health_file)
            if tunables is not None:
                health.tunables = tunables.report()
            health.write("running")
        serve(
            service,
            server,
            unix_listener=listener,
            proxy_uid=cfg.get("proxy_uid"),
            health=health,
            tunables=tunables,
        )
        return OK
    except KeyboardInterrupt:
        return OK
    except UnsafeSocket as error:
        failure = error
        _socket_refused_line(error)
        if health is None and args.health_file:
            # The refusal is visible in the health file too (``alert``), not only the journal.
            health = GuardianHealth(args.health_file)
        if health is not None:
            health.alert = "unsafe_socket"
        if error.config_refused:
            print('{"state":"unavailable","reason":"config_refused","alert":"unsafe_socket"}')
            return CONFIG_REFUSED
        print('{"state":"unavailable","reason":"unsafe_socket"}')
        return RUNTIME_FAILURE
    except Exception as error:
        failure = error
        print('{"state":"unavailable","reason":"service_prerequisite_or_runtime_failure"}')
        return RUNTIME_FAILURE
    finally:
        if health is not None:
            health.stop(failure)
        if service:
            service.close()
        if resolver is not None:
            resolver.close()


if __name__ == "__main__":
    raise SystemExit(main())
