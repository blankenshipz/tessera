"""Why a provider call was not sent, and the nested wait budgets in front of it (ADR 0235).

A leaf module (standard library only) shared by the provider transport, the trusted server,
the guardian and the live check, so the closed vocabulary has exactly one definition.

**Pre-send classes.** A provider request that failed before any request bytes were written
gets one closed token (``PRESEND_DETAILS``) plus the exception's *type name*. Never the
exception text: it can carry an address, a path or (for a library bug) a payload fragment.

- Transport tokens (``TRANSPORT_PRESEND``): the DNS lookup, the TCP connect race (with the
  family when only one was tried), the TLS handshake, our own code before the connect, and the
  host failing to give us a thread or memory.
- Trusted-server tokens (``SERVER_PRESEND``): a committed claim refused by the server's own
  use-time checks before the provider call (``request``), so a slow guardian or a stale
  preflight never reads like a transport failure.

``PLATFORM_FAULTS`` are deterministic or security faults (a certificate or hostname check
failed: interception or a clock fault; our own code raised before connecting). Retrying them
cannot help, so they are never retryable infrastructure.

**Budget nesting.** ``check_budget_nesting`` takes rows ``(inner, inner_seconds, outer,
outer_seconds)`` and raises ``BudgetNestingError`` naming the first row whose inner wait does
not fit its outer bound. Modules call it at import on their own constants, so an inverted
constant fails at import, not as a "create not sent" in production.
"""

from __future__ import annotations

import errno
import re
import socket
import ssl

# ---- closed vocabulary ----------------------------------------------------------------------

DNS_FAILURE = "dns_failure"  # the resolver answered with an error (NXDOMAIN, EAI_AGAIN, ...)
DNS_TIMEOUT = "dns_timeout"  # the resolver did not answer within the request deadline
CONNECT_TIMEOUT = "connect_timeout"  # every connect attempt was still pending at the deadline
CONNECT_REFUSED = "connect_refused"
NET_UNREACHABLE = "net_unreachable"
CONNECT_ERROR = "connect_error"  # any other socket error while connecting
TLS_TIMEOUT = "tls_timeout"
TLS_VERIFY_FAILED = "tls_verify_failed"  # certificate or hostname verification failed
TLS_ERROR = "tls_error"  # any other handshake failure before the deadline
LOCAL_FAULT = "local_fault"  # our own code raised before any connect (spec, payload, config)
HOST_RESOURCE = "host_resource"  # no thread or memory for the bounded resolver or watchdog

RECHECK_REFUSED = "recheck_refused"  # a use-time claim recheck refused the committed claim
CREDENTIAL_RECHECK = "credential_recheck"  # the management credential check failed at use time
PREFLIGHT_STALE_AFTER_READY = "preflight_stale_after_ready"  # still stale after the re-read
GUARDIAN_NOT_READY = "guardian_not_ready"  # the guardian's ``ready`` raised or timed out

FAMILY_TOKENS = {"ipv4": CONNECT_TIMEOUT + "_ipv4", "ipv6": CONNECT_TIMEOUT + "_ipv6"}

TRANSPORT_PRESEND = frozenset(
    {
        DNS_FAILURE,
        DNS_TIMEOUT,
        CONNECT_TIMEOUT,
        *FAMILY_TOKENS.values(),
        CONNECT_REFUSED,
        NET_UNREACHABLE,
        CONNECT_ERROR,
        TLS_TIMEOUT,
        TLS_VERIFY_FAILED,
        TLS_ERROR,
        LOCAL_FAULT,
        HOST_RESOURCE,
    }
)
SERVER_PRESEND = frozenset(
    {RECHECK_REFUSED, CREDENTIAL_RECHECK, PREFLIGHT_STALE_AFTER_READY, GUARDIAN_NOT_READY}
)
PRESEND_DETAILS = TRANSPORT_PRESEND | SERVER_PRESEND
PLATFORM_FAULTS = frozenset({TLS_VERIFY_FAILED, LOCAL_FAULT})

# The live-check receipt reason and the campaign failure class of a create that was not sent
# because of a platform fault: never retried as infrastructure, never a class fallback.
PLATFORM_FAULT_REASON = "create_not_sent_platform_fault"
PLATFORM_FAULT_CLASS = "platform_fault_presend"

_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
ERROR_TYPE_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
_UNREACHABLE = {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN}


def platform_fault(detail: object) -> bool:
    """True for a pre-send class that no retry can fix (``PLATFORM_FAULTS``)."""
    return detail in PLATFORM_FAULTS


class ResolveError(OSError):
    """The bounded resolver thread's lookup raised (an answer, not a deadline)."""

    def __init__(self, error: BaseException) -> None:
        super().__init__("resolve_failed")
        self.cause_type = type(error).__name__


class HostResourceError(RuntimeError):
    """The host could not start the bounded resolver or watchdog thread (or ran out of memory)."""

    def __init__(self, error: BaseException) -> None:
        super().__init__("host_resource")
        self.cause_type = type(error).__name__


def start_thread(thread) -> None:
    """``thread.start()``, with a failure to start reported as ``HostResourceError``."""
    try:
        thread.start()
    except (RuntimeError, MemoryError) as error:
        raise HostResourceError(error) from None


def error_type(error: BaseException | None) -> str | None:
    """The reviewed type name of ``error`` (its wrapped cause's for our own wrappers); never text."""
    if error is None:
        return None
    name = getattr(error, "cause_type", None) or type(error).__name__
    return name if type(name) is str and _TYPE_NAME.fullmatch(name) else None


def mark(error: BaseException, stage: str, *, families=None) -> BaseException:
    """Tag ``error`` with the connect stage it came from (``resolve``, ``connect``, ``tls``)."""
    try:
        if getattr(error, "presend_stage", None) is None:
            error.presend_stage = stage
        if families is not None and getattr(error, "attempted_families", None) is None:
            error.attempted_families = tuple(sorted(set(families)))
    except AttributeError:  # an exception type with __slots__: untagged, classified by type
        pass
    return error


def _is_timeout(error: BaseException) -> bool:
    return isinstance(error, TimeoutError) or (
        isinstance(error, ssl.SSLError) and "timed out" in str(getattr(error, "reason", "") or "")
    )


def classify(error: BaseException, *, stage: str | None = None) -> str:
    """The closed pre-send token for ``error``, raised before any request bytes were written.

    ``stage`` is where the request was: ``local`` (before the connect started) or ``connect``
    (inside it); a tag ``mark`` put on the exception (``resolve``, ``connect``, ``tls``) wins.
    Without either the type decides. Anything unrecognised inside the connect is
    ``connect_error``; anything unrecognised before it is ``local_fault``."""
    if isinstance(error, (HostResourceError, MemoryError)):
        return HOST_RESOURCE
    stage = getattr(error, "presend_stage", None) or stage
    if stage == "local":
        return LOCAL_FAULT
    from .address_family import AddressFamilyConfigError

    if isinstance(error, AddressFamilyConfigError):
        return LOCAL_FAULT  # the operator's family preference is invalid: configuration
    if isinstance(error, ssl.SSLCertVerificationError) or isinstance(
        error, getattr(ssl, "CertificateError", ())
    ):
        return TLS_VERIFY_FAILED
    if stage == "resolve" or isinstance(error, (ResolveError, socket.gaierror)):
        if isinstance(error, TimeoutError):
            return DNS_TIMEOUT
        return DNS_FAILURE
    if isinstance(error, TimeoutError) and error.args[:1] == ("resolve_deadline",):
        return DNS_TIMEOUT
    if stage == "tls" or isinstance(error, ssl.SSLError):
        if _is_timeout(error) or getattr(error, "deadline_passed", False):
            return TLS_TIMEOUT
        return TLS_ERROR
    if isinstance(error, TimeoutError):
        families = getattr(error, "attempted_families", None) or ()
        if len(families) == 1 and families[0] in FAMILY_TOKENS:
            return FAMILY_TOKENS[families[0]]
        return CONNECT_TIMEOUT
    if isinstance(error, ConnectionRefusedError) or getattr(error, "errno", None) == (
        errno.ECONNREFUSED
    ):
        return CONNECT_REFUSED
    if getattr(error, "errno", None) in _UNREACHABLE:
        return NET_UNREACHABLE
    if isinstance(error, OSError):
        return CONNECT_ERROR
    return LOCAL_FAULT if stage is None else CONNECT_ERROR


# ---- budget nesting -------------------------------------------------------------------------


class BudgetNestingError(AssertionError):
    """An inner wait that does not fit its outer bound (raised at import by the owning module)."""


def check_budget_nesting(rows) -> None:
    """Raise ``BudgetNestingError`` for the first row whose inner wait exceeds its outer bound.

    Each row is ``(inner_name, inner_seconds, outer_name, outer_seconds)``; equal is allowed."""
    for inner, inner_seconds, outer, outer_seconds in rows:
        if not (
            isinstance(inner_seconds, (int, float))
            and isinstance(outer_seconds, (int, float))
            and 0 <= inner_seconds <= outer_seconds
        ):
            raise BudgetNestingError(
                f"{inner}={inner_seconds!r} does not fit {outer}={outer_seconds!r}"
            )
