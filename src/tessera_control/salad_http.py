"""Fixed-origin management wire transport; authority remains the caller's responsibility.

Schema: https://docs.salad.com/api-specs/salad-cloud.yaml (0.9.0-alpha.17).
No retry, redirect, environment proxy, or endpoint override. The only logging is one
WARNING line per request that failed before it was sent, with closed tokens and an
exception type name (ADR 0235), never a value. Observations
are provider claims, never independent termination/no-writers evidence. The caller
owns SecretBuffer lifetime. Python/http.client necessarily copy the header value.
"""

import http.client
import json
import logging
import random
import re
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from . import salad_presend
from .address_family import connect_within
from .remote_execution_models import ExecutionSelection
from .salad_call_stats import outcome_for_status
from .salad_container_log import container_output_diagnostic, summarize_container_log
from .salad_events import summarize_events
from .salad_proxy_contract import ProxyResult
from .salad_resources import check_salad_resources
from .salad_secrets import SecretBuffer
from .store import canonical_digest, utc_now

_LOG = logging.getLogger(__name__)

HOST = "api.salad.com"
PREFIX = "/api/public"
LIMIT = 65536
# Total client deadline per request, covering DNS, connect, TLS, send and the whole
# response. Reads stay short. The create POST gets longer: live, Salad accepted (and
# later created) a create that our former 2 s deadline had already abandoned. The
# guardian's dispatch-chain bound includes this value (salad_safety_service).
READ_DEADLINE_SECONDS = 2
CREATE_DEADLINE_SECONDS = 12
# Keys that mean a group-list page may be one of several: such a page proves nothing.
PAGINATION_HINTS = (
    "next",
    "page",
    "continu",
    "cursor",
    "token",
    "offset",
    "more",
    "link",
    "total",
)
# The project group list (GET .../containers, ``list_container_groups``) takes no query
# parameters and returns ``{"items": [...]}`` with no page, page_size, total or cursor
# field; the published schema caps ``items`` at ``maxItems: 100``. So the list is the
# whole collection only when it holds fewer than LIST_COMPLETE_BELOW items and no
# pagination key: a list of 100 (or, against the schema, more) may be truncated and
# never proves a name absent. Each group object runs to kilobytes, so a project with
# tens of groups outgrows the 64 KiB read cap: the list read alone gets LIST_LIMIT
# (room for 100 groups of up to ~40 KiB each), still a bounded, single read.
LIST_COMPLETE_BELOW = 100
# The 2xx statuses a container-group DELETE may answer (ADR 0228): documented 202 (accepted),
# and 200/204 (done, possibly with no body). Each is an acknowledged delete, never parsed.
DELETE_OK_STATUSES = frozenset({200, 202, 204})
LIST_LIMIT = 4 * 1024 * 1024
# One system-events read (``query_log_entries``): bounded page and time range. Salad limits log
# queries per day (a 429 lasts until 00:00 UTC), so the caller makes at most one per operation.
EVENTS_PAGE_SIZE = 50
EVENTS_WINDOW_SECONDS = 2 * 3600
EVENTS_LIMIT = 1024 * 1024
LOGS_PAGE_SIZE = 50


def _group_not_found(data):
    """A ProblemDetails-shaped 404 body for the exact-name read, nothing looser.

    Observed live (read-only GET), a missing group in an existing project and a
    missing project return the identical body ``{"type": ".../rfc9110#section-
    15.5.5", "title": "Not Found", "status": 404, "traceId": "..."}`` with no
    ``detail``. So the body cannot tell a missing group from a missing project and
    ``detail`` is neither required nor interpreted: project existence is proven
    only by the separate project group-list read. HTML, empty, non-JSON and
    non-object bodies, or a conflicting ``status``/``title``, stay unknown.
    """
    if type(data) is not dict:
        return False
    if "status" in data and (type(data["status"]) is not int or data["status"] != 404):
        return False
    return "title" not in data or data["title"] == "Not Found"


def _group_gone_body(data):
    """The provider's definitive "this container group does not exist" answer.

    Stricter than ``_group_not_found`` (which a lost-create probe pairs with a project
    list read): a bound group's deletion is claimed only from the full ProblemDetails
    404 shape, an integer ``status`` of 404 and the title "Not Found". A bare or
    conflicting object stays an ordinary failed read.
    """
    return (
        type(data) is dict
        and type(data.get("status")) is int
        and data["status"] == 404
        and data.get("title") == "Not Found"
    )


# A clean client rejection of a create: the request was fully answered with one of
# these statuses and a ProblemDetails object. 401/403/404/409/429/5xx stay unknown.
REJECTION_STATUSES = (400, 422)
SUMMARY_CHARS = 200
SUMMARY_FIELDS = 16


def _summary_text(value):
    """Printable, single-line, bounded provider text, or None when absent/not text."""
    if type(value) is not str:
        return None
    text = "".join(c if c.isprintable() else " " for c in value).strip()
    return text[:SUMMARY_CHARS] or None


def _json_content_type(value):
    """``application/problem+json`` or ``application/json``, parameters allowed."""
    if type(value) is not str:
        return False
    media = value.split(";", 1)[0].strip().lower()
    return media in {"application/problem+json", "application/json"}


def _problem_rejection(data, status):
    """Bounded non-secret summary of a ProblemDetails 400/422 body, else None.

    Shape (RFC 9457 as Salad serves it; observed live on 400s and the 404): a JSON
    object with a non-empty string ``type`` (a URL or a short code such as
    ``invalid_query_syntax``), a string ``title`` and an integer ``status`` equal
    to the HTTP status; ``detail``, ``instance`` and ``traceId`` strings when
    present; ``errors`` an object (ASP.NET validation: field -> list of messages)
    when present. ``errors`` keys (field paths) are kept, never values. The
    summary is diagnostics only, never absence evidence.
    """
    if type(data) is not dict:
        return None
    if type(data.get("status")) is not int or data["status"] != status:
        return None
    if type(data.get("type")) is not str or not data["type"] or type(data.get("title")) is not str:
        return None
    if any(k in data and type(data[k]) is not str for k in ("detail", "instance", "traceId")):
        return None
    errors = data.get("errors")
    if errors is not None and type(errors) is not dict:
        return None
    fields = sorted(text for text in map(_summary_text, errors or ()) if text)[:SUMMARY_FIELDS]
    return dict(
        status=status,
        title=_summary_text(data.get("title")),
        detail=_summary_text(data.get("detail")),
        error_fields=[f[:128] for f in fields],
    )


def _shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class BoundedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS with a real total deadline: ``timeout`` seconds from construction.

    DNS runs in a bounded thread and connect gets only the remaining time, racing
    the address families (``address_family.connect_within``, ADR 0229) so a hung
    family cannot spend the deadline; ``address_family`` names the family that
    connected. After connect a watchdog shuts the socket down at the deadline, so
    TLS, send and every response read end by then too. Certificate and hostname
    checks are the default HTTPS context's, unchanged.
    """

    def __init__(self, host, *, port=443, timeout):
        super().__init__(host, port=port, timeout=timeout)
        self._deadline = time.monotonic() + timeout
        self._watchdog = None
        self.address_family = None

    def _left(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("connection_deadline")
        return left

    def connect(self):
        self._left()
        if self._watchdog is not None:  # a keep-alive reconnect: the old socket is gone
            self._watchdog.cancel()
        sock, self.address_family = connect_within(self.host, self.port, self._deadline)
        try:
            self._watchdog = threading.Timer(self._left(), _shutdown, (sock,))
            self._watchdog.daemon = True
            salad_presend.start_thread(self._watchdog)
            sock.settimeout(self._left())
        except BaseException:
            sock.close()
            raise
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException as error:
            sock.close()
            # The watchdog shuts the socket at the deadline: a handshake it cut is a timeout.
            if time.monotonic() >= self._deadline:
                try:
                    error.deadline_passed = True
                except AttributeError:
                    pass
            salad_presend.mark(error, "tls")
            raise

    def close(self):
        if self._watchdog is not None:
            self._watchdog.cancel()
        super().close()


# Per-request deadline the guardian's provider-read retry budget is sized against
# (every read; a create gets CREATE_DEADLINE_SECONDS).
REQUEST_TIMEOUT_SECONDS = READ_DEADLINE_SECONDS
# ADR 0235: the preflight's reads share ONE connection (one DNS lookup, connect race and TLS
# handshake) and ONE total deadline, so the whole preflight fits the use-time freshness bounds
# it is judged against (``remote_execution_salad.PREFLIGHT_INTENT_MAX_AGE_SECONDS``; the budget
# table is asserted in ``salad_server``). Each read still has its own READ_DEADLINE_SECONDS.
PREFLIGHT_READ_TOTAL_SECONDS = READ_DEADLINE_SECONDS
# ADR 0288: a fresh preflight that fails with a 429, a 5xx, a timeout or a connection failure is
# read again, inside ONE total budget (the first attempt included). Each attempt keeps its own
# PREFLIGHT_READ_TOTAL_SECONDS, a new attempt starts only when it (and its pause) still fits the
# budget, and every attempt stamps its own ``observed_at``, so a success is as fresh as any single
# preflight and the ADR 0235 age bounds hold per attempt. The budget plus the use-time recheck
# margin must fit ``DISPATCH_RECHECK_SECONDS`` (asserted in ``salad_server.budget_table``).
# Pauses grow exponentially with jitter; a Retry-After the provider sent is honoured up to a cap.
PREFLIGHT_RETRY_BUDGET_SECONDS = 5.0
PREFLIGHT_RETRY_BASE_SECONDS = 0.25
PREFLIGHT_RETRY_MAX_PAUSE_SECONDS = 1.0
PREFLIGHT_RETRY_AFTER_CAP_SECONDS = 2.0
# Longest Retry-After (seconds) a failure record keeps; a larger or non-numeric value is dropped.
RETRY_AFTER_RECORD_MAX_SECONDS = 3600
# The current thread's preflight connection, if any (never shared across threads).
_SESSIONS = threading.local()


FIELD_NAME = re.compile(r"[a-z][a-z_.\-]{0,47}")  # no digits: never a UUID or other value
DETAIL_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _field_name(name):
    """A reviewed field name for a diagnostic, or None: never a value or a path."""
    return name if type(name) is str and FIELD_NAME.fullmatch(name) else None


def _mismatch(field, reason="identity_mismatch"):
    return _Failure(reason, field=field)


# Exact provider reads (``send`` operations): a local bound that runs out inside one is
# re-raised as ``TimeoutError``, never turned into an "unknown" readback.
READ_OPERATIONS = frozenset({"read_group", "read_instance"})


# Request kinds only the call counter names (v0.150.0). A failure record keeps ``other`` for
# them, so ProxyResult's closed vocabulary (validated by the executor) is unchanged.
COUNTER_ONLY_KINDS = frozenset({"stop", "start", "delete"})


def _record_kind(kind):
    return "other" if kind in COUNTER_ONLY_KINDS else kind


def _html_media_type(value):
    """Whether a Content-Type header names ``text/html`` (the media type only)."""
    return type(value) is str and value.split(";", 1)[0].strip().lower() == "text/html"


def _retry_after_seconds(value):
    """A Retry-After header as whole seconds (delta-seconds form only), else None."""
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,5}", value.strip()):
        return None
    seconds = int(value.strip())
    return seconds if seconds <= RETRY_AFTER_RECORD_MAX_SECONDS else None


_CONNECTION_CLASSES = (
    ("dns", (salad_presend.DNS_FAILURE, salad_presend.DNS_TIMEOUT)),
    (
        "connect",
        (
            salad_presend.CONNECT_TIMEOUT,
            *salad_presend.FAMILY_TOKENS.values(),
            salad_presend.CONNECT_REFUSED,
            salad_presend.NET_UNREACHABLE,
            salad_presend.CONNECT_ERROR,
        ),
    ),
    ("tls", (salad_presend.TLS_TIMEOUT, salad_presend.TLS_VERIFY_FAILED, salad_presend.TLS_ERROR)),
)


def connection_class(result):
    """Closed class of a failed read that carried no HTTP status: ``dns``, ``connect``, ``tls``,
    ``read_timeout`` (the request was sent and the deadline passed), ``reset`` or None."""
    if getattr(result, "http_status", None) is not None:
        return None
    presend = getattr(result, "presend", None)
    for name, tokens in _CONNECTION_CLASSES:
        if presend in tokens:
            return name
    detail = getattr(result, "detail", None)
    if detail == "timeout":
        return "read_timeout"
    return "reset" if detail == "reset" else None


def retryable_read_failure(result):
    """True for a failed read a later identical read may pass: HTTP 429, any 5xx, a timeout, a
    reset or a DNS/connect/TLS failure. Never another 4xx (403, 404 ...), a malformed or
    mismatched answer, or a platform fault (certificate verification, local fault)."""
    if getattr(result, "status", None) == "observed" or result.reason != "provider_unavailable":
        return False
    status = result.http_status
    if status is not None:
        return status == 429 or 500 <= status <= 599
    if salad_presend.platform_fault(result.presend):
        return False
    return connection_class(result) is not None


def retry_preflight(
    read,
    *,
    sleep=time.sleep,
    clock=time.monotonic,
    jitter=None,
    budget=None,
):
    """``read()`` (one preflight, a ``ProxyResult``), repeated while it fails retryably.

    Returns ``(result, attempts)`` where ``result`` is the first observed result or the last
    failure and ``attempts`` the number of reads made. A new read starts only when its pause and
    its own PREFLIGHT_READ_TOTAL_SECONDS still fit PREFLIGHT_RETRY_BUDGET_SECONDS from the first
    read, so the whole loop never exceeds the budget. The pause is exponential with jitter
    (between half and all of it), at least the provider's Retry-After capped at
    PREFLIGHT_RETRY_AFTER_CAP_SECONDS. ``sleep``, ``clock`` and ``jitter`` (a callable returning a
    float in [0, 1)) are injectable so tests never sleep. A failure that is not retryable returns
    at once."""
    budget = PREFLIGHT_RETRY_BUDGET_SECONDS if budget is None else budget
    if jitter is None:
        jitter = random.random
    started = clock()
    attempts = 0
    while True:
        result = read()
        attempts += 1
        if result.status == "observed" or not retryable_read_failure(result):
            return result, attempts
        pause = min(
            PREFLIGHT_RETRY_MAX_PAUSE_SECONDS,
            PREFLIGHT_RETRY_BASE_SECONDS * 2 ** (attempts - 1),
        )
        pause *= 0.5 + 0.5 * jitter()
        if result.retry_after_seconds is not None:
            pause = max(pause, min(result.retry_after_seconds, PREFLIGHT_RETRY_AFTER_CAP_SECONDS))
        if clock() - started + pause + PREFLIGHT_READ_TOTAL_SECONDS > budget:
            return result, attempts
        sleep(pause)


def _unexpected(error):
    """The closed failure for an unexpected parsing error (a missing key names the key)."""
    field = _field_name(error.args[0]) if isinstance(error, KeyError) and error.args else None
    return _Failure("malformed_response", field=field)


class _Failure(Exception):
    def __init__(
        self,
        reason,
        observation=None,
        *,
        detail=None,
        field=None,
        http_status=None,
        retry_after=None,
    ):
        self.reason = reason
        # The exact HTTP status of a non-2xx answer (100-599) and its Retry-After in whole
        # seconds, when the provider sent one. Never a body, header text or URL.
        self.http_status = (
            http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        )
        self.retry_after = (
            retry_after
            if type(retry_after) is int and 0 <= retry_after <= RETRY_AFTER_RECORD_MAX_SECONDS
            else None
        )
        # Closed diagnostics only (see ProxyResult.detail / .field); never values.
        self.detail = detail if type(detail) is str and DETAIL_NAME.fullmatch(detail) else None
        self.field = _field_name(field)
        # Non-secret diagnostics (state, pending change, instance-count keys), never a body.
        self.observation = observation
        # ADR 0235: set only when the request failed before any bytes were sent.
        self.presend = None
        self.error_type = None


class _Rejected(_Failure):
    """A clean provider rejection of a create, with its bounded summary."""

    def __init__(self, summary, reason="provider_rejected_request"):
        super().__init__(reason)
        self.summary = summary


# A create POST that provably never left this process (a local error, DNS or connect
# failure before any request bytes were written) cannot create a group later, unlike an
# uncertain reply. It is reported like a clean rejection (status 0: no HTTP exchange) so
# the guardian may release the reservation after its own absence reads, instead of
# holding the single-operation fence until the route deadline plus the lost-create margin.
NOT_SENT_SUMMARY = dict(
    status=0,
    title="The create request was not sent",
    detail=None,
    error_fields=[],
)


def not_sent_summary(detail=None):
    """The status-0 summary, carrying the closed pre-send ``detail`` (ADR 0235) when known.

    The guardian stores it with the report; the token says which producer saw what (the
    transport's DNS/connect/TLS/local class, or the trusted server's own refusal), never a
    value."""
    return dict(
        NOT_SENT_SUMMARY, detail=detail if detail in salad_presend.PRESEND_DETAILS else None
    )


def _not_sent(presend=None, error_type=None):
    error = _Rejected(not_sent_summary(presend), reason="request_not_sent")
    error.presend = presend if presend in salad_presend.PRESEND_DETAILS else None
    error.detail = error.presend
    error.error_type = error_type
    return error


def _uuid(value):
    if type(value) is not str or not re.fullmatch(
        r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", value
    ):
        raise _Failure("malformed_response")
    return UUID(value).hex


def _integer(value, *, maximum=2**31 - 1):
    if type(value) is not int or not 0 <= value <= maximum:
        raise _Failure("malformed_response")
    return value


# A group that is about to start must read as stopped, with no change in flight and no live
# instance. Salad answers a fresh group as pending for a moment, so ``start`` reads it again a few
# times (reads only; the single start POST is unchanged) before it refuses. The wait is short on
# purpose: the executor's own heartbeat and the guardian's silence bound run through this call.
START_SETTLE_SECONDS = 10.0
START_SETTLE_POLL_SECONDS = 1.0
# Failed reads (429, 5xx, timeout, reset, connect) one ``start`` may repeat before its POST, all
# inside START_SETTLE_SECONDS: nothing was sent yet, so a read blip must not end the start.
START_READ_RETRIES = 2
# The ``request_kind`` of a failed start that never entered its POST: ``_request`` names the kind
# before anything of the request is sent, and only the start's exact group reads have this one
# (a failed start POST reads ``other``). The live check relies on it to tell a start that ended
# in its reads from one that may have reached Salad.
START_READ_KIND = "read_group"
_COUNT_KEYS = ("allocating_count", "creating_count", "running_count", "stopping_count")


def _instance_counts(raw):
    """Normalize a group's instance counts, tolerating shapes a CPU-only group may report.

    Returns ``(counts, complete, keys)``: the four known counts (a missing one is zero), whether
    all four were reported, and the key names Salad sent. An absent, null or empty object means
    no instance was reported; a known key that is not a non-negative integer is malformed (fail
    closed), and an unknown ``*_count`` key with a positive integer counts as a live instance.
    """
    if raw is None:
        raw = {}
    if type(raw) is not dict:
        raise _Failure("malformed_response")
    counts = {key: 0 for key in _COUNT_KEYS}
    for key in _COUNT_KEYS:
        if key in raw:
            counts[key] = _integer(raw[key])
    for key, value in raw.items():
        if key not in _COUNT_KEYS and type(key) is str and key.endswith("_count"):
            if _integer(value) > 0:
                counts[key] = value  # a count we do not know by name still means instances
    # The key names go into receipts: keep only count-shaped names, bounded in number and length.
    keys = sorted(
        k for k in raw if type(k) is str and len(k) <= 40 and re.fullmatch(r"[a-z_]+_count", k)
    )[:16]
    return counts, all(key in raw for key in _COUNT_KEYS), keys


def group_settled(group):
    """True for a group that reads stopped, has no change in flight and no live instance."""
    return (
        group.get("state") == "stopped"
        and group.get("pending_change") is False
        and not any(group.get("instance_status_counts", {}).values())
    )


def _refusal_diagnostics(group):
    """What a start refusal records so the cause is visible (no secret, no body).

    Nested under ``refusal`` so nothing downstream can mistake a refusal for a group readback."""
    return dict(
        refusal=dict(
            state=group.get("state"),
            pending_change=group.get("pending_change"),
            instance_status_counts=dict(group.get("instance_status_counts", {})),
            instance_count_keys=list(group.get("instance_count_keys", [])),
            instance_counts_complete=group.get("instance_counts_complete"),
        )
    )


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def check_management_credential(organization, secret, *, connection_factory=BoundedHTTPSConnection):
    """One read-only GET of the organization's quotas with ``secret``: proves the management
    credential is accepted. Same vetted fixed-origin request path (no retry, redirect or proxy).
    Returns None; raises ``_Failure`` whose ``reason`` is a closed string, never a body."""
    if type(secret) is not SecretBuffer or not secret._buffer:
        raise _Failure("credential_unavailable")
    if not isinstance(organization, str) or not re.fullmatch(
        r"[a-z][a-z0-9-]{0,61}[a-z0-9]", organization
    ):
        raise _Failure("organization_invalid")
    probe = SaladHTTPTransport._credential_probe(connection_factory)
    try:
        _, quotas = probe._request("GET", f"{PREFIX}/organizations/{organization}/quotas", secret)
    except _Failure as failure:
        # The request path reports every non-success status as provider_unavailable and keeps
        # the last status on the probe (never in a result): a 401/403 is the provider refusing
        # the key.
        if failure.reason == "provider_unavailable" and probe._last_status in (401, 403):
            raise _Failure("credential_rejected") from None
        raise
    try:
        _integer(quotas["container_groups_quotas"]["container_replicas_quota"])
    except (KeyError, TypeError):
        raise _Failure("malformed_response") from None


class SaladHTTPTransport:
    """Pin an immutable server selection; factory injection is for isolated tests only.

    preflight(selection, secret) and send(operation, selection, provider_id, secret)
    return ProxyResult. IDs are the actual UUID encoded as 32 lowercase hex digits,
    not Tessera operation IDs. read_group with None is lost-create reconciliation.
    read_instance reads the exact group's instance collection, not arbitrary IDs.
    """

    @classmethod
    def _credential_probe(cls, connection_factory):
        """A transport with no execution selection, for the one read-only credential check
        (``check_management_credential``). ``_request`` uses only these two attributes; a change
        that makes it use more must set them here (the credential-check tests exercise it)."""
        probe = object.__new__(cls)
        probe._factory, probe._post_sent, probe._last_status = connection_factory, False, None
        probe._observer = probe._session = probe._gate = probe._request_seconds = None
        return probe

    def attach(self, *, observer=None, session=None, gate=None, request_seconds=None):
        """Optional per-transport hooks (v0.150.0). ``observer(kind, outcome, seconds, flags)``
        is told about every request this transport attempts, with closed tokens only; it can
        never change a result. ``gate(kind)`` is called just before each request is connected or
        sent, so another process's limiter can count it (ADR 0349); it cannot refuse one.
        ``session`` and ``request_seconds`` are stored for the kept-open connection and the
        limiter; ``None`` (the default) is today's behaviour."""
        self._observer, self._session = observer, session
        self._gate, self._request_seconds = gate, request_seconds

    def __init__(
        self,
        selection,
        *,
        connection_factory=BoundedHTTPSConnection,
        sleep=time.sleep,
        clock=time.monotonic,
    ):
        self._sleep, self._clock = sleep, clock
        self._observer = self._session = self._gate = self._request_seconds = None
        self._selection = ExecutionSelection.model_validate_json(selection.model_dump_json())
        s = self._selection
        p, r = s.salad, s.resources
        if s.target != "salad_container" or p is None or p.execution is None:
            raise ValueError("exact Salad executable selection required")
        if not all(
            re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]", x)
            for x in (p.organization, p.project, p.group)
        ) or not re.fullmatch(r"attempt-[a-f0-9]{32}", p.group):
            raise ValueError("reserved Salad names required")
        if r.cpu_millicores % 1000 or r.memory_mb < 1024 or r.disk_mb < 1024:
            raise ValueError("Salad resources cannot represent this selection exactly")
        if r.gpu_count == 0:
            # CPU-only container (ADR 0062): no GPU class is requested, and cost is estimated
            # from the operator's reviewed CPU rates, which must therefore be present.
            if r.gpu_class is not None or p.execution.cpu_rate is None:
                raise ValueError("a CPU-only Salad selection needs operator CPU rates and no GPU")
        elif r.gpu_count != 1:
            raise ValueError("single GPU selection required")
        else:
            try:
                _uuid(r.gpu_class)
            except _Failure:
                raise ValueError("exact Salad GPU class UUID required") from None
        # The reviewed Salad priority: ``high`` unless the selection names ``batch`` (a GPU
        # route only; the selection model refuses it on a CPU-only route).
        self._priority = p.priority or "high"
        self._factory = connection_factory
        self._digest = canonical_digest(s.model_dump(mode="json"))
        self._org = f"{PREFIX}/organizations/{p.organization}"
        self._groups = f"{self._org}/projects/{p.project}/containers"
        self._group = f"{self._groups}/{p.group}"
        self._resources = dict(
            cpu=r.cpu_millicores // 1000,
            memory=r.memory_mb,
            storage_amount=r.disk_mb * 1024 * 1024,
            gpu_classes=[r.gpu_class] if r.gpu_count else [],
        )
        self._spec = dict(
            name=p.group,
            autostart_policy=False,
            replicas=1,
            restart_policy="never",
            country_codes=[p.country.lower()],
            **{"scheduled-scaling-enabled": False, "scaling-actions": []},
            container=dict(
                image=s.manifests.image,
                command=[p.execution.command, *p.execution.argv],
                environment_variables=dict(p.execution.env),
                resources=self._resources,
                priority=self._priority,
            ),
        )

    def _check(self, selection, secret):
        if selection.model_dump(mode="json") != self._selection.model_dump(mode="json"):
            raise _Failure("identity_mismatch")
        if type(secret) is not SecretBuffer or not secret._buffer:
            raise _Failure("credential_unavailable")
        if not all(33 <= b <= 126 for b in secret._buffer):
            raise _Failure("credential_unavailable")

    def _request(
        self,
        method,
        path,
        secret,
        body=None,
        *,
        absent_ok=False,
        rejection_ok=False,
        total=READ_DEADLINE_SECONDS,
        limit=LIMIT,
    ):
        """One bounded request. Only with ``absent_ok`` is a fully read (Content-Length
        matched when sent), in-deadline HTTP 404 returned, as ``(404, parsed JSON
        object)``; every other non-2xx, and any other 404, stays a failure.

        Only with ``rejection_ok`` (the create POST) does a fully read, in-deadline
        HTTP 400/422 whose body is a ProblemDetails object raise ``_Rejected`` with a
        bounded summary; any other body for those statuses, and every other non-2xx,
        stays ``provider_unavailable``/``malformed_response``.

        ``limit`` bounds the body; only the project group-list read passes LIST_LIMIT."""
        started = time.monotonic()
        connection = None
        session = getattr(_SESSIONS, "current", None)  # a preflight's one connection (ADR 0235)
        if session is not None and session["owner"] is not self:
            session = None
        # v0.150.0: the guardian loop thread's kept-open connection, for GETs only, never inside
        # a preflight and never on another thread (``salad_keepalive.ProviderSession``).
        kept = getattr(self, "_session", None) if session is None and method == "GET" else None
        # A transport built with another connection factory (an isolated test's fake) keeps it:
        # the session stands in only for the factory it names.
        if kept is not None and (
            not kept.usable() or getattr(kept, "replaces", None) != self._factory
        ):
            kept = None
        kept_reused = stale_retry = completed = clean = False
        self._request_kind = self._classify_request(method, path)
        # Observer-only facts (v0.150.0 call counter); none of them changes a result.
        self._last_http_status = status = None
        caught, html, reused, retry_after = None, False, False, None
        self._address_family = None  # set only once this request's connect succeeded
        self._presend = None  # (token, type name) only for a request that was never sent
        phase = "local"  # local -> connect -> sent
        try:
            # One deadline across request/headers/body. No inherited HTTP proxy.
            # ``total`` is READ_DEADLINE_SECONDS, or CREATE_DEADLINE_SECONDS for create.
            deadline = time.monotonic() + total
            if session is not None:
                # Preflight reads share one connection, and one total deadline.
                deadline = min(deadline, session["deadline"])
                if session["connection"] is None:
                    session["connection"] = self._factory(
                        HOST, port=443, timeout=PREFLIGHT_READ_TOTAL_SECONDS
                    )
                connection = session["connection"]
            elif kept is not None and (acquired := kept.acquire(deadline)) is not None:
                connection, kept_reused = acquired
            else:
                kept = None
                connection = self._factory(HOST, port=443, timeout=total)
            headers = {
                "Salad-Api-Key": secret._buffer.decode("ascii"),
                "Accept": "application/json",
            }
            payload = None if body is None else json.dumps(body, allow_nan=False).encode()
            if payload is not None:
                headers["Content-Type"] = "application/json"
                if secret.contains_in(payload):
                    raise _Failure("credential_unavailable")
            gate = getattr(self, "_gate", None)
            if gate is not None:
                try:
                    gate(self._request_kind)
                except TimeoutError:
                    raise  # the caller's own wall bound, never the gate's answer
                except Exception:
                    pass
            # Connect first: a DNS or connect failure means no request bytes were sent.
            # A reused kept connection makes no connect, so its phase goes straight to "sent".
            connect = getattr(connection, "connect", None)
            if kept_reused:
                reused = True
            elif callable(connect) and (session is None or session["connected"] is not connection):
                phase = "connect"
                connect()
                if session is not None:
                    session["connected"] = connection
            else:
                phase = "connect"
                reused = session is not None
            family = getattr(connection, "address_family", None)
            self._address_family = family if family in ("ipv4", "ipv6") else None
            phase = "sent"
            if method == "POST":
                self._post_sent = True
            try:
                connection.request(method, path, body=payload, headers=headers)
                self._remaining(connection, deadline)
                response = connection.getresponse()
            except (
                ConnectionResetError,
                BrokenPipeError,
                http.client.BadStatusLine,
                # A TLS peer that closed the kept socket shows as an SSL EOF on the write or
                # on the first read (both OSError, neither of the above).
                ssl.SSLEOFError,
                ssl.SSLZeroReturnError,
            ):
                if not kept_reused or stale_retry:
                    raise
                # A reused kept connection the provider had already closed, before any reply
                # byte: discard it, reconnect and resend this GET once, inside the same deadline.
                stale_retry, kept_reused = True, False
                kept.discard()
                self._remaining(connection, deadline)
                connection, kept_reused = kept.acquire(deadline)
                phase = "connect"
                connection.connect()
                family = getattr(connection, "address_family", None)
                self._address_family = family if family in ("ipv4", "ipv6") else None
                phase = "sent"
                connection.request(method, path, body=payload, headers=headers)
                self._remaining(connection, deadline)
                response = connection.getresponse()
            status = response.status
            self._last_status = status  # read only by the credential probe, never reported
            self._last_http_status = status
            getheader = getattr(response, "getheader", None)
            declared = getheader("Content-Length") if callable(getheader) else None
            content_type = getheader("Content-Type") if callable(getheader) else None
            html = _html_media_type(content_type)
            if not 200 <= status < 300 and callable(getheader):
                retry_after = _retry_after_seconds(getheader("Retry-After"))
            self._remaining(connection, deadline)
            raw = bytearray()
            while len(raw) <= limit:
                self._remaining(connection, deadline)
                chunk = response.read1(min(4096, limit + 1 - len(raw)))
                if not chunk:
                    # Kept only after a clean exchange: the body read to its end, no
                    # ``Connection: close``, and not a 429 or 5xx (v0.150.0).
                    clean = not getattr(response, "will_close", True) and not (
                        status == 429 or status >= 500
                    )
                    break
                raw.extend(chunk)
            html = html or raw.lstrip()[:1] == b"<"
            clean = clean and not html
            if len(raw) > limit or secret.contains_in(raw):
                raise _Failure("malformed_response")
            if 300 <= status < 400:
                raise _Failure("redirect_denied")
            if rejection_ok and status in REJECTION_STATUSES:
                if not _json_content_type(content_type):
                    raise _Failure("provider_unavailable")  # e.g. a gateway HTML page
                if declared is not None and (
                    not str(declared).isdigit() or int(declared) != len(raw)
                ):
                    raise _Failure("provider_unavailable")  # short or overlong body
                try:
                    data = json.loads(
                        raw,
                        object_pairs_hook=_object,
                        parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
                    )
                except (ValueError, UnicodeError):
                    raise _Failure("provider_unavailable") from None
                summary = _problem_rejection(data, status)
                if summary is None or secret.contains_in(
                    json.dumps(summary, sort_keys=True).encode()
                ):
                    raise _Failure("provider_unavailable")
                raise _Rejected(summary)
            if absent_ok and status == 404:
                if declared is not None and (
                    not str(declared).isdigit() or int(declared) != len(raw)
                ):
                    raise _Failure("malformed_response")  # short or overlong body
                data = json.loads(
                    raw,
                    object_pairs_hook=_object,
                    parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
                )
                if type(data) is not dict:
                    raise _Failure("malformed_response")
                completed = True
                return status, data
            if status == 202 or (method == "DELETE" and status in DELETE_OK_STATUSES):
                # A DELETE's 2xx is acknowledged by status alone: Salad may answer it with no
                # JSON body (204), so the body is never parsed (ADR 0228).
                completed = True
                return status, None
            if status not in {200, 201}:
                raise _Failure(
                    "provider_unavailable",
                    http_status=status,
                    retry_after=_retry_after_seconds(
                        getheader("Retry-After") if callable(getheader) else None
                    ),
                    # A 429 on the one events read is Salad's daily log-query quota (ADR 0196);
                    # every other request keeps the status-class token its readers parse.
                    detail="rate_limited"
                    if status == 429 and method == "POST" and path.endswith("/log-entries")
                    else f"non_2xx_{status // 100}xx"
                    if 100 <= status < 600
                    else "non_2xx_other",
                )
            data = json.loads(
                raw,
                object_pairs_hook=_object,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
            )
            if type(data) is not dict:
                raise _Failure("malformed_response")
            completed = True
            return status, data
        except _Failure as error:
            if error.reason == "malformed_response":
                caught = "malformed"
            elif error.detail == "timeout":
                caught = "timeout"
            if phase != "sent":
                self._note_presend(error, salad_presend.LOCAL_FAULT, error.reason)
            raise
        except (ValueError, UnicodeError) as error:
            caught = "malformed"
            failure = _Failure("malformed_response", field="body")
            if phase != "sent":
                self._note_presend(failure, salad_presend.classify(error, stage=phase), error)
            raise failure from None
        except TimeoutError as error:
            caught = "timeout"
            failure = _Failure("provider_unavailable", detail="timeout")
            if phase != "sent":
                self._note_presend(failure, salad_presend.classify(error, stage=phase), error)
            raise failure from None
        except (OSError, http.client.HTTPException) as error:
            caught = "reset"
            failure = _Failure("provider_unavailable", detail="reset")
            if phase != "sent":
                self._note_presend(failure, salad_presend.classify(error, stage=phase), error)
            raise failure from None
        except Exception as error:
            failure = _Failure("provider_unavailable")
            if phase != "sent":
                self._note_presend(failure, salad_presend.classify(error, stage=phase), error)
            raise failure from None
        finally:
            if kept is not None:
                # Any exception (the alarm's asynchronous TimeoutError included) discards: a
                # half-read connection is never reused.
                if connection is not None:
                    kept.release(connection, completed and clean)
            elif connection is not None and (session is None or phase != "sent"):
                if session is not None:
                    session["connection"] = session["connected"] = None
                try:
                    connection.close()
                except Exception:
                    pass
            observer = getattr(self, "_observer", None)
            if observer is not None:
                try:
                    if phase != "sent":
                        outcome = phase  # "local" (refused before connect) or "connect"
                    elif status is None or caught == "timeout" or caught == "reset":
                        outcome = caught or "reset"
                    elif caught == "malformed" and 200 <= status < 300:
                        outcome = "malformed"
                    else:
                        outcome = outcome_for_status(status)
                    observer(
                        self._request_kind,
                        outcome,
                        time.monotonic() - started,
                        {
                            "html": html,
                            "reused": reused,
                            "stale_retry": stale_retry,
                            "retry_after": retry_after,
                        },
                    )
                except Exception:
                    pass

    def _note_presend(self, failure, token, error):
        """Record (and log once) why this request was never sent: a closed token and a type name.

        ``error`` is the exception, or for the transport's own closed refusal its reason."""
        name = error if type(error) is str else salad_presend.error_type(error)
        failure.presend, failure.error_type = token, name
        self._presend = (token, name)
        _LOG.warning(
            "salad provider request not sent: kind=%s detail=%s error_type=%s",
            self._request_kind,
            token,
            name,
        )

    def _classify_request(self, method, path):
        """Closed kind of the provider request (never the path itself)."""
        if method == "POST" and path.endswith("/availability/sce-gpu-availability"):
            return "availability"
        if method == "POST" and path.endswith("/log-entries"):
            return "read_logs" if getattr(self, "_reading_logs", False) else "read_events"
        if method == "POST" and path == self._groups:
            return "create"
        if method == "POST" and path == f"{self._group}/stop":
            return "stop"
        if method == "POST" and path == f"{self._group}/start":
            return "start"
        if method == "DELETE" and path == self._group:
            return "delete"
        if method != "GET":
            return "other"
        if path.endswith("/quotas"):
            return "quotas"
        if path.endswith("/gpu-classes"):
            return "gpu_classes"
        if path.endswith("/instances"):
            return "read_instance"
        if path == self._groups:
            return "list"
        if path == self._group:
            return "read_group"
        return "other"

    @staticmethod
    def _remaining(connection, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Failure("provider_unavailable", detail="timeout")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)

    def _group_identity(self, data, provider_id):
        p = self._selection.salad
        actual = _uuid(data["id"])
        if provider_id is not None and actual != provider_id:
            raise _mismatch("id")
        for key, wanted in (
            ("name", p.group),
            ("organization_name", p.organization),
            ("project_name", p.project),
        ):
            if data[key] != wanted:
                raise _mismatch(key)
        return actual

    def _group_observation(self, data, provider_id):
        p = self._selection.salad
        actual = self._group_identity(data, provider_id)
        expected = self._spec
        for key in (
            "name",
            "autostart_policy",
            "replicas",
            "restart_policy",
            "country_codes",
            "scheduled-scaling-enabled",
            "scaling-actions",
        ):
            if type(data[key]) is not type(expected[key]) or data[key] != expected[key]:
                raise _mismatch(key)
        if data["organization_name"] != p.organization:
            raise _mismatch("organization_name")
        if data["project_name"] != p.project:
            raise _mismatch("project_name")
        container = data["container"]
        for key in ("image", "command", "environment_variables"):
            # A missing field cannot establish the reviewed executable profile,
            # including the case where the approved environment is empty.
            if key not in container or container[key] != expected["container"][key]:
                raise _mismatch(f"container.{key}")
        if self._selection.resources.gpu_count == 0:
            # Salad runs a group without a GPU at its lowest priority whatever was sent and
            # may echo that level (``batch``) or nothing (``null``) back, so a CPU readback
            # accepts the sent value, ``batch`` or no value. Any other level is drift.
            if data.get("priority") not in (None, "high", "batch"):
                raise _mismatch("priority")
        elif data["priority"] != self._priority:
            raise _mismatch("priority")
        if type(data["pending_change"]) is not bool:
            raise _mismatch("pending_change")
        for key, value in self._resources.items():
            found = container["resources"].get(key)
            if key == "gpu_classes" and value == [] and found in (None, []):
                continue  # a CPU-only group: Salad may omit an empty GPU list
            if type(found) is not type(value) or found != value:
                raise _mismatch(f"container.resources.{key}")
        for key in (
            "networking",
            "queue_connection",
            "queue_autoscaler",
            "startup_probe",
            "readiness_probe",
            "liveness_probe",
        ):
            if data.get(key) is not None:
                raise _mismatch(key)
        for key in ("logging", "registry_authentication"):
            if container.get(key) is not None:
                raise _mismatch(f"container.{key}")
        state = data["current_state"]["status"]
        if state not in {"pending", "running", "stopped", "succeeded", "failed", "deploying"}:
            raise _mismatch("current_state.status", "malformed_response")
        counts, complete, keys = _instance_counts(
            data["current_state"].get("instance_status_counts")
        )
        return dict(
            provider_id=actual,
            state=state,
            instance_status_counts=counts,
            # False when the group did not report all four counts (a CPU-only group may omit
            # them): admission still reads it as no live instance, but a stop is never
            # *confirmed* from counts Salad did not send.
            instance_counts_complete=complete,
            instance_count_keys=keys,
            pending_change=data["pending_change"],
            version=_integer(data["version"]),
        )

    def _result(self, observation, *, pending=False, observed_at=None):
        return ProxyResult(
            status="pending" if pending else "observed",
            reason="accepted_pending" if pending else "observed",
            address_family=getattr(self, "_address_family", None),
            observation=dict(
                observation, selection_digest=self._digest, observed_at=observed_at or utc_now()
            ),
        )

    def _failed(self, error):
        if isinstance(error, _Rejected):
            # Still "unknown": a rejection is the provider's claim. Only the guardian's
            # own exact-name and project-list reads may release the reservation.
            # ADR 0235: a create not sent names its closed class and the exception type.
            return ProxyResult(
                status="unknown",
                reason=error.reason,
                detail=error.detail,
                request_kind="create",
                presend=error.presend,
                error_type=error.error_type,
                address_family=getattr(self, "_address_family", None),
                observation=dict(
                    provider_rejection=error.summary,
                    selection_digest=self._digest,
                    observed_at=utc_now(),
                ),
            )
        return ProxyResult(
            status="unknown",
            reason=error.reason,
            detail=error.detail,
            field=error.field,
            http_status=error.http_status,
            retry_after_seconds=error.retry_after,
            request_kind=_record_kind(getattr(self, "_request_kind", None)),
            presend=getattr(error, "presend", None),
            error_type=getattr(error, "error_type", None),
            address_family=getattr(self, "_address_family", None),
            observation=None
            if error.observation is None
            else dict(error.observation, selection_digest=self._digest, observed_at=utc_now()),
        )

    @staticmethod
    def _require_stopped(group):
        # This is provider-side admission, not independent no-writers evidence.
        if not group_settled(group):
            raise _Failure("admission_denied", _refusal_diagnostics(group))

    def _start_reads(self, secret):
        """``(read, deadline)`` for one start: ``read()`` is the exact group GET, repeated after
        a retryable failure at most START_READ_RETRIES times over the whole start and never past
        ``deadline`` (START_SETTLE_SECONDS from here, which also bounds ``_settle``). Any other
        failure (identity, malformed, a 4xx) raises at once. Reads only: a failure raised here, or
        by the settle check after it, leaves the result with ``request_kind`` START_READ_KIND, so
        a reader can prove that the start POST was never attempted."""
        deadline = self._clock() + START_SETTLE_SECONDS
        left = START_READ_RETRIES

        def read():
            nonlocal left
            while True:
                try:
                    return self._request("GET", self._group, secret)[1]
                except _Failure as error:
                    pause = max(START_SETTLE_POLL_SECONDS, error.retry_after or 0)
                    if (
                        left <= 0
                        or not retryable_read_failure(error)
                        or self._clock() + pause >= deadline
                    ):
                        raise
                    left -= 1
                self._sleep(pause)

        return read, deadline

    def _settle(self, group, provider_id, read, deadline):
        """Re-read a not-yet-settled group a few times; return the last observation.

        Stops at the first settled read, at a live (allocating, creating or running) instance,
        or at ``deadline`` (``_start_reads``); the caller then refuses with what was observed.
        """
        counts = group["instance_status_counts"]
        while (
            not group_settled(group)
            and group["state"] in {"pending", "stopped"}
            and not any(v for k, v in counts.items() if k != "stopping_count")
            and self._clock() < deadline
        ):
            self._sleep(START_SETTLE_POLL_SECONDS)
            group = self._group_observation(read(), provider_id)
            counts = group["instance_status_counts"]
        return group

    def _cpu_rate(self):
        """The reviewed operator CPU rate for this selection; no provider read exists for it."""
        r = self._selection.resources
        hourly = self._selection.salad.execution.cpu_rate.hourly_usd(r.cpu_millicores, r.memory_mb)
        if not hourly.is_finite() or hourly <= 0:
            raise _Failure("malformed_response")
        return dict(
            gpu_class_id=None,
            hourly_price_usd=format(hourly, "f"),
            price_basis="operator_cpu_rate_not_actual_cost",
            resource_bounds="not_published",
        )

    def _read_gpu_class(self, secret):
        if self._selection.resources.gpu_count == 0:
            return self._cpu_rate()
        status, data = self._request("GET", f"{self._org}/gpu-classes", secret)
        if status != 200:
            raise _Failure("malformed_response")
        items = data["items"]
        if type(items) is not list or len(items) > 100:
            raise _Failure("malformed_response")
        selected_id = self._selection.resources.gpu_class
        matches = [item for item in items if _uuid(item["id"]) == _uuid(selected_id)]
        if len(matches) != 1:
            raise _Failure("identity_mismatch")
        selected = matches[0]
        if "gpu_count" in selected and _integer(selected["gpu_count"]) != 1:
            raise _Failure("admission_denied")
        # Optional in the provider schema. The public
        # gpu-classes response publishes NO bounds for any class; then there is no
        # local compatibility proof and Salad's own create validation decides. A
        # partial set is inconsistent and stays unknown; a full set is enforced.
        # RAM is MB; storage is bytes, not MB; CPU is an integer core count.
        kinds = (("vcpu", "cpu"), ("ram", "memory"), ("storage", "storage_amount"))
        bound_fields = [f"{edge}_{kind}" for kind, _ in kinds for edge in ("min", "max")]
        published = [field in selected for field in bound_fields]
        if any(published) and not all(published):
            raise _Failure("malformed_response")
        for kind, resource in kinds if all(published) else ():
            maximum = 2**63 - 1 if kind == "storage" else 2**31 - 1
            low = _integer(selected[f"min_{kind}"], maximum=maximum)
            high = _integer(selected[f"max_{kind}"], maximum=maximum)
            if low > high:
                raise _Failure("malformed_response")
            if not low <= self._resources[resource] <= high:
                raise _Failure("admission_denied")
        prices = selected["prices"]
        if type(prices) is not list or not 1 <= len(prices) <= 100:
            raise _Failure("malformed_response")
        # The published rate of the route's own priority (``high`` unless it names ``batch``).
        matching = [price for price in prices if price["priority"] == self._priority]
        if len(matching) != 1:
            raise _Failure("malformed_response")
        raw_price = matching[0]["price"]
        if (
            type(raw_price) is not str
            or len(raw_price) > 20
            or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", raw_price)
        ):
            raise _Failure("malformed_response")
        price = Decimal(raw_price)
        if not price.is_finite() or price <= 0:
            raise _Failure("malformed_response")
        # Published GPU USD/hour includes CPU/RAM ("GPU rates include vCPUs and
        # RAM", docs.salad.com billing). Storage billing is undocumented and
        # unmodelled. Only running seconds are billed (allocation/download are
        # free); this read is a rate/estimate input, never invoice or cost proof.
        return dict(
            gpu_class_id=selected_id,
            hourly_price_usd=format(price, "f"),
            price_basis="published_gpu_hourly_rate_not_actual_cost",
            resource_bounds="enforced" if all(published) else "not_published",
        )

    def gpu_class(self, selection, secret):
        """One bounded read of current class compatibility and the published rate of the
        route's priority (``high`` unless the reviewed selection names ``batch``).

        No caller/env price input, cache, or implicit retry. A guardian may use this
        rate for conservative exposure estimates, not actual invoiced usage.
        """
        try:
            self._check(selection, secret)
            observed_at = utc_now()
            return self._result(self._read_gpu_class(secret), observed_at=observed_at)
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def _list_groups(self, secret):
        """The one project group-list read; every caller goes through it.

        Returns ``(items, complete, paged)``. A reached, well-formed list (HTTP 200,
        an ``items`` list of objects with string names) proves the project exists.
        ``paged`` is True when the body carries a pagination key. ``complete`` is True
        only when the list is the whole collection: fewer than LIST_COMPLETE_BELOW
        items and not ``paged`` (see LIST_COMPLETE_BELOW).
        Only a complete list can prove a name absent. Any failed, oversized or
        malformed read raises ``_Failure``, never an empty or partial result.
        """
        _, data = self._request("GET", self._groups, secret, limit=LIST_LIMIT)
        items = data.get("items")
        if type(items) is not list or not all(
            type(g) is dict and type(g.get("name")) is str for g in items
        ):
            raise _Failure("malformed_response")
        paged = any(hint in key.lower() for key in data for hint in PAGINATION_HINTS)
        return items, not paged and len(items) < LIST_COMPLETE_BELOW, paged

    def _find_group(self, secret):
        """Exact reserved group observation, or None when its absence is proven.

        The list read proves the project exists and finds the group when listed. When
        the list cannot prove absence (100+ items, or a pagination key), the exact-name
        read decides: a fully read ProblemDetails 404 on that name (in a project the
        list just reached) is absence; a 200 is the group. Anything else fails closed.
        """
        name = self._selection.salad.group
        items, complete, _ = self._list_groups(secret)
        matching = [g for g in items if g["name"] == name]
        if len(matching) > 1:
            raise _Failure("identity_mismatch")
        if matching:
            return self._group_observation(matching[0], None)
        if complete:
            return None
        status, data = self._request("GET", self._group, secret, absent_ok=True)
        if status == 404:
            if not _group_not_found(data):
                raise _Failure("malformed_response")
            return None
        if status != 200:
            raise _Failure("malformed_response")
        return self._group_observation(data, None)

    def preflight(self, selection, secret):
        """Four requests (five when the group list cannot prove absence) over ONE connection,
        with a PREFLIGHT_READ_TOTAL_SECONDS total (ADR 0235); each read keeps its own deadline.

        Stamp the earliest read. The caller must enforce admission's five-second
        freshness window; a slow preflight can legitimately expire before admission.
        """
        outer = getattr(_SESSIONS, "current", None)
        session = _SESSIONS.current = dict(
            owner=self,
            connection=None,
            connected=None,
            deadline=time.monotonic() + PREFLIGHT_READ_TOTAL_SECONDS,
        )
        try:
            return self._preflight(selection, secret)
        finally:
            _SESSIONS.current = outer
            if session["connection"] is not None:
                try:
                    session["connection"].close()
                except Exception:
                    pass

    def _preflight(self, selection, secret):
        try:
            self._check(selection, secret)
            observed_at = utc_now()
            found = self._find_group(secret)
            matching = found is not None
            group = found or {}
            _, quotas = self._request("GET", f"{self._org}/quotas", secret)
            quota = quotas["container_groups_quotas"]
            maximum = _integer(quota["container_replicas_quota"])
            used = _integer(quota["container_replicas_used"])
            gpu = self._read_gpu_class(secret)
            if self._selection.resources.gpu_count == 0:
                # Salad publishes a GPU availability read only; a CPU-only create is left to
                # the provider's own allocation (a stalled one hits the route deadline). This
                # constant is NOT evidence that capacity exists.
                count = 1
            else:
                _, availability = self._request(
                    "POST",
                    f"{self._org}/availability/sce-gpu-availability",
                    secret,
                    dict(self._resources, country_codes=self._spec["country_codes"]),
                )
                count = _integer(availability["available_gpu_high"])
            return self._result(
                dict(
                    group,
                    **gpu,
                    project_exists=True,
                    group_absent=not matching,
                    # Stopped groups do NOT count toward
                    # container_replicas_used, so starting one needs room for a
                    # replica. If the exact group is already counted, no increment.
                    quota_ok=used < maximum or (bool(matching) and 1 <= used <= maximum),
                    available=count > 0,
                ),
                observed_at=observed_at,
            )
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def inspect_stop(self, selection, provider_id, secret):
        """Server-only stop preflight: exact scope/name/bound UUID, no drift gate.

        This is an identity observation, NOT stopped-state or execution readiness.
        It is deliberately not a public proxy operation or a relaxed read_group.
        """
        try:
            self._check(selection, secret)
            if not isinstance(provider_id, str) or not re.fullmatch(r"[a-f0-9]{32}", provider_id):
                raise _Failure("identity_mismatch")
            _, data = self._request("GET", self._group, secret)
            return self._result(
                dict(provider_id=self._group_identity(data, provider_id), state="unknown")
            )
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def read_absence(self, selection, secret):
        """Server-only lost-create evidence for the exact reserved name. Not a proxy op.

        ``group_not_found`` is True only for an authenticated, fully read HTTP 404 on
        the exact reserved group path with a ProblemDetails-shaped JSON body (see
        ``_group_not_found``). That 404 alone does not prove the project exists: only
        the list read below does. A transport error, timeout, redirect, 401/403, 5xx
        or a non-ProblemDetails 404 body is a failure (status "unknown"), never
        absence. A 200/202 on the exact name is ``group_not_found=False``.
        Only after a definite 404 the project's group list is read; it is the only
        proof that the project (and so the meaning of the 404) exists.
        ``list_read`` (from ``_list_groups``) is "absent" for a complete list (fewer
        than 100 well-formed items, no pagination keys) without the name,
        "absent_partial" for a reached, well-formed list of 100+ items without it,
        "present" when any item has the name, and "unavailable" when the read failed,
        was malformed or carries pagination keys (unless it already shows the name).
        """
        try:
            self._check(selection, secret)
            status, data = self._request("GET", self._group, secret, absent_ok=True)
            if status != 404:
                return self._result(dict(group_not_found=False, list_read="present"))
            if not _group_not_found(data):
                raise _Failure("malformed_response")
            try:
                items, complete, paged = self._list_groups(secret)
            except _Failure:
                list_read = "unavailable"
            else:
                if any(g["name"] == selection.salad.group for g in items):
                    list_read = "present"
                elif complete:
                    list_read = "absent"
                elif not paged:
                    list_read = "absent_partial"
                else:
                    list_read = "unavailable"
            return self._result(dict(group_not_found=True, list_read=list_read))
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def list_groups(self, selection, secret):
        """Server-only: the project's group names from ONE list read, for a guardian pass to share.

        ``list_read`` is "complete" when the list is the whole collection (``_list_groups``:
        fewer than LIST_COMPLETE_BELOW items, no pagination key) and "partial" for a reached,
        well-formed list that may be truncated (100+ items, or a pagination key). A failed or
        malformed read is a failure (status "unknown"), never an empty list. The list API takes
        no page or cursor parameter (see LIST_COMPLETE_BELOW), so its one page is the whole
        read: a partial list never proves a name absent. ``names`` holds every listed name."""
        try:
            self._check(selection, secret)
            items, complete, _ = self._list_groups(secret)
            return self._result(
                dict(
                    list_read="complete" if complete else "partial",
                    names=sorted({g["name"] for g in items}),
                    count=len(items),
                )
            )
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def read_name(self, selection, secret):
        """Server-only: one exact read of the reserved group name, with no list read.

        ``group_not_found`` is True only for a fully read ProblemDetails 404 (as in
        ``read_absence``), False for a 200/202. Anything else is a failure (status "unknown"),
        never absence. Alone it never proves the project exists: a caller pairs it with a list
        read (``list_groups``) before treating the 404 as absence."""
        try:
            self._check(selection, secret)
            status, data = self._request("GET", self._group, secret, absent_ok=True)
            if status != 404:
                return self._result(dict(group_not_found=False))
            if not _group_not_found(data):
                raise _Failure("malformed_response")
            return self._result(dict(group_not_found=True))
        except _Failure as error:
            return self._failed(error)
        except Exception as error:
            return self._failed(_unexpected(error))

    def _read_events(self, provider_id, secret):
        """One org-scoped ``query_log_entries`` call for this group's ``instance_controller``
        events, reduced to closed tokens (``salad_events``); no body text leaves the call."""
        if provider_id is None:
            raise _Failure("identity_mismatch")
        p = self._selection.salad
        end = datetime.now(UTC).replace(microsecond=0)
        body = dict(
            start_time=(end - timedelta(seconds=EVENTS_WINDOW_SECONDS)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            end_time=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            page_size=EVENTS_PAGE_SIZE,
            sort_order="desc",
            query=(
                'resource.type = "instance_controller" '
                f'AND resource.labels.project_name = "{p.project}" '
                f'AND resource.labels.container_group_name = "{p.group}"'
            ),
        )
        _, data = self._request(
            "POST", f"{self._org}/log-entries", secret, body, limit=EVENTS_LIMIT
        )
        items = data.get("items")
        if type(items) is not list:
            raise _Failure("malformed_response", field="items")
        return self._result(dict(provider_id=provider_id, **summarize_events(items)))

    def _read_logs(self, provider_id, secret):
        """One org-scoped ``query_log_entries`` call for this group's container logs, reduced
        to a bounded sanitized tail (``salad_container_log``); no body text leaves unsanitized."""
        if provider_id is None:
            raise _Failure("identity_mismatch")
        p = self._selection.salad
        end = datetime.now(UTC).replace(microsecond=0)
        body = dict(
            start_time=(end - timedelta(seconds=EVENTS_WINDOW_SECONDS)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            end_time=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            page_size=LOGS_PAGE_SIZE,
            sort_order="desc",
            query=(
                'resource.type = "container" '
                f'AND resource.labels.project_name = "{p.project}" '
                f'AND resource.labels.container_group_name = "{p.group}"'
            ),
        )
        self._reading_logs = True
        _, data = self._request(
            "POST", f"{self._org}/log-entries", secret, body, limit=EVENTS_LIMIT
        )
        items = data.get("items")
        if type(items) is not list:
            raise _Failure("malformed_response", field="items")
        return self._result(
            dict(
                provider_id=provider_id,
                container_log=summarize_container_log(items),
                # ADR 0262: the longer redacted diagnostic of the same page; never evidence.
                container_output=container_output_diagnostic(items),
            )
        )

    def send(self, operation, selection, provider_id, secret):
        self._post_sent = None  # None: no create POST attempted in this call
        self._presend = None
        self._reading_logs = False
        try:
            self._check(selection, secret)
            if provider_id is not None and not re.fullmatch(r"[a-f0-9]{32}", provider_id):
                raise _Failure("identity_mismatch")
            if operation == "create_stopped":
                if provider_id is not None:
                    raise _Failure("identity_mismatch")
                try:
                    # Refuse a shape Salad's documented limits reject before any POST.
                    check_salad_resources(self._selection.resources)
                except ValueError:
                    raise _Failure("admission_denied") from None
                self._post_sent = False  # _request sets True only right before sending
                status, data = self._request(
                    "POST",
                    self._groups,
                    secret,
                    self._spec,
                    rejection_ok=True,
                    total=CREATE_DEADLINE_SECONDS,
                )
                if status == 202:
                    return self._result(dict(state="unknown", response_status=202), pending=True)
                if status != 201:
                    raise _Failure("malformed_response")
                group = self._group_observation(data, None)
                if (
                    group["state"] in {"pending", "stopped"}
                    and not group_settled(group)
                    and not any(group["instance_status_counts"].values())
                ):
                    # A new autostart=false group answers 201 as pending, or as stopped with a
                    # change still in flight, before it settles. Keep its verified identity but
                    # report unknown/pending; the caller settles it with exact reads (a bounded
                    # poll) and start is admitted only after one reads settled.
                    return self._result(
                        dict(group, state="unknown", response_status=201), pending=True
                    )
                self._require_stopped(group)
                return self._result(group)
            if operation == "read_events":
                return self._read_events(provider_id, secret)
            if operation == "read_logs":
                return self._read_logs(provider_id, secret)
            if operation not in {"read_group", "read_instance", "start", "stop", "delete"}:
                raise _Failure("admission_denied")
            if operation != "read_group" and provider_id is None:
                raise _Failure("identity_mismatch")
            if operation in {"read_group", "read_instance"} and provider_id is not None:
                # The group was seen to exist (the caller holds its provider id), so a
                # definitive 404 on the GROUP resource itself means it was deleted. Only
                # this request: a 404 on the instances sub-resource below is "no instance
                # yet" for an unstarted group, never group-gone. Any other 404 shape, or a
                # 404 whose body cannot be read, stays the ordinary failed read.
                self._last_status = None
                try:
                    status, data = self._request("GET", self._group, secret, absent_ok=True)
                except _Failure as failure:
                    if failure.reason == "malformed_response" and self._last_status == 404:
                        raise _Failure(
                            "provider_unavailable", detail="non_2xx_4xx", http_status=404
                        ) from None
                    raise
                if status == 404:
                    if _group_gone_body(data):
                        raise _Failure("group_gone")
                    raise _Failure("provider_unavailable", detail="non_2xx_4xx", http_status=404)
            elif operation == "start":
                read, settle_by = self._start_reads(secret)
                data = read()
            else:
                _, data = self._request("GET", self._group, secret)
            # Stop only the bound tenant/project/name/UUID even if mutable
            # workload configuration drifted. Such drift still fences every
            # execution/read/delete path; a stop acknowledgement stays pending.
            group = (
                {"provider_id": self._group_identity(data, provider_id)}
                if operation == "stop"
                else self._group_observation(data, provider_id)
            )
            if operation == "read_group":
                return self._result(group)
            if operation == "read_instance":
                # A group that was never started has no instance resource yet: a fully read
                # 404 there, on a group whose exact read just passed identity and is not
                # running, means "no instance yet" (the same as an empty list), never a
                # failed read. Any other non-2xx, or a 404 for a running group, still fails.
                status, data = self._request(
                    "GET", f"{self._group}/instances", secret, absent_ok=True
                )
                if status == 404:
                    if group["state"] == "running" or not _group_not_found(data):
                        raise _Failure("provider_unavailable")
                    data = {"instances": []}
                instances = data["instances"]
                if type(instances) is not list or len(instances) > 1:
                    raise _Failure("reallocation_uncertain")
                normalized = []
                for instance in instances:
                    state = instance["state"]
                    if state not in {
                        "allocating",
                        "downloading",
                        "creating",
                        "running",
                        "stopping",
                    }:
                        raise _Failure("malformed_response")
                    normalized.append(
                        dict(
                            instance_id=_uuid(instance["id"]),
                            machine_id=_uuid(instance["machine_id"]),
                            state=state,
                            version=_integer(instance["version"]),
                        )
                    )
                return self._result(dict(group, instances=normalized))
            if operation == "start":
                # Recheck the immediately preceding exact GET, not stale preflight, after a
                # short bounded settle: a freshly created group can still read pending for a
                # moment. Reads only; the one start POST below is never repeated, and a group
                # with a live instance is refused at once. Caller has consumed its claim;
                # failure never resets or retries it.
                group = self._settle(group, provider_id, read, settle_by)
                self._require_stopped(group)
            path = self._group if operation == "delete" else f"{self._group}/{operation}"
            method = "DELETE" if operation == "delete" else "POST"
            if operation == "delete":
                # ADR 0228: any acknowledged 2xx is a delete; a ProblemDetails 404 right after
                # the identity read above means the group is already gone (idempotent).
                status, data = self._request(method, path, secret, absent_ok=True)
                if status == 404:
                    if not _group_not_found(data):
                        raise _Failure("malformed_response")
                    return self._result(
                        dict(
                            provider_id=group["provider_id"],
                            state="deleted",
                            response_status=404,
                            already_gone=True,
                        )
                    )
                if status not in DELETE_OK_STATUSES:
                    raise _Failure("malformed_response")
                return self._result(
                    dict(provider_id=group["provider_id"], state="unknown", response_status=status),
                    pending=True,
                )
            status, _ = self._request(method, path, secret)
            if status != 202:
                raise _Failure("malformed_response")
            return self._result(
                dict(provider_id=group["provider_id"], state="unknown", response_status=202),
                pending=True,
            )
        except _Failure as error:
            if self._post_sent is False and not isinstance(error, _Rejected):
                # Nothing reached the provider: keep why (ADR 0235), a closed token and a type.
                token, name = self._presend or (salad_presend.LOCAL_FAULT, error.reason)
                return self._failed(_not_sent(token, name))
            return self._failed(error)
        except Exception as error:
            if self._post_sent is False:
                token, name = self._presend or (
                    salad_presend.classify(error, stage="local"),
                    salad_presend.error_type(error),
                )
                if self._presend is None:
                    _LOG.warning(
                        "salad provider request not sent: kind=create detail=%s error_type=%s",
                        token,
                        name,
                    )
                return self._failed(_not_sent(token, name))
            if isinstance(error, TimeoutError) and operation in READ_OPERATIONS:
                # A caller's own bound ran out (the live check's wall bound) inside an exact
                # read: re-raise it so the caller's stall path sees a timeout, never a recorded
                # "unknown" status (which a running route's hold must not be keyed on).
                raise
            return self._failed(_unexpected(error))
