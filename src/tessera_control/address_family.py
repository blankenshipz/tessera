"""Bounded, address-family-robust TCP connect for provider HTTPS clients (ADR 0229).

A provider name may resolve to IPv6 first while IPv6 is black-holed on the host: a
plain ``socket.create_connection`` then spends the whole request deadline on one
hung attempt. ``connect_within`` resolves every address (bounded), orders them per
the operator's preference and races them RFC 8305 style: one attempt starts, the
next starts after ``ATTEMPT_DELAY_SECONDS`` or as soon as an attempt fails, the
first completed connect wins, and every other socket is closed before returning.
Everything (DNS included) ends by the caller's absolute deadline; no thread other
than the (pre-existing) bounded resolver thread is used.

A failure here means no request bytes were written: it is raised only after every
attempted address failed (``TimeoutError`` when the deadline ended the race,
otherwise the last ``OSError``). Failures carry the stage they came from
(``presend_stage``: ``resolve`` or ``connect``) and the families tried, and a resolver
error (``ResolveError``) is told apart from the resolve deadline (``TimeoutError``),
so the caller can name the closed pre-send class (``salad_presend``, ADR 0235).

Operator knob: ``TESSERA_PROVIDER_ADDRESS_FAMILY`` = ``auto`` (default: resolver
order, interleaved, raced), ``prefer_ipv4`` (IPv4 first, IPv6 raced as fallback),
``ipv4_only`` or ``ipv6_only``.
"""

import errno
import os
import selectors
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .salad_presend import ResolveError, mark, start_thread

ENVIRONMENT_VARIABLE = "TESSERA_PROVIDER_ADDRESS_FAMILY"
PREFERENCES = ("auto", "prefer_ipv4", "ipv4_only", "ipv6_only")
DEFAULT_PREFERENCE = "auto"
# RFC 8305 section 5 recommends 250 ms between connection attempts.
ATTEMPT_DELAY_SECONDS = 0.25
FAMILY_NAMES = {socket.AF_INET: "ipv4", socket.AF_INET6: "ipv6"}
# (family, sockaddr), as ``resolve`` returns them.
Address = tuple[int, tuple[Any, ...]]
_IN_PROGRESS = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EAGAIN}


class AddressFamilyConfigError(OSError):
    """The operator's address-family preference is not one of ``PREFERENCES``.

    An ``OSError`` so a provider call configured this way fails as a connect failure
    (nothing sent); services also validate at startup (``configured_preference``)."""


def configured_preference(environ: Mapping[str, str] | None = None) -> str:
    """The operator's preference (``auto`` when unset); an unknown value is refused."""
    value = (os.environ if environ is None else environ).get(ENVIRONMENT_VARIABLE, "")
    value = value.strip().lower() or DEFAULT_PREFERENCE
    if value not in PREFERENCES:
        raise AddressFamilyConfigError("address_family_preference_invalid")
    return value


def _family(entry):
    family, sockaddr = entry[0], entry[4]
    if family in FAMILY_NAMES:
        return family
    # Tolerate resolvers (and test doubles) that do not fill in the family.
    return socket.AF_INET6 if len(sockaddr) == 4 or ":" in str(sockaddr[0]) else socket.AF_INET


def resolve(host: str, port: int, timeout: float) -> list[Address]:
    """Every (family, sockaddr) for ``host``, in resolver order, de-duplicated; getaddrinfo
    is bounded by ``timeout`` (a stuck resolver thread is abandoned)."""
    found = {}

    def run():
        try:
            found["addresses"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception as error:  # an answer (NXDOMAIN, EAI_AGAIN...), not a deadline
            found["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    start_thread(thread)  # a host that cannot start it raises HostResourceError (ADR 0235)
    thread.join(max(0.0, timeout))
    if "error" in found:
        raise ResolveError(found["error"])  # type name only; never the resolver's text
    entries = found.get("addresses")
    if entries is None:
        raise TimeoutError("resolve_deadline")
    if not entries:
        raise ResolveError(socket.gaierror(socket.EAI_NONAME, "no_address"))
    seen, addresses = set(), []
    for entry in entries:
        family, sockaddr = _family(entry), tuple(entry[4])
        if (family, sockaddr) not in seen:
            seen.add((family, sockaddr))
            addresses.append((family, sockaddr))
    return addresses


def order(addresses: Sequence[Address], preference: str) -> list[Address]:
    """Attempt order: filter for ``*_only``, then interleave the families (RFC 8305 section
    4), starting with IPv4 for ``prefer_ipv4`` and with the resolver's first family else."""
    if preference not in PREFERENCES:
        raise AddressFamilyConfigError("address_family_preference_invalid")
    if preference == "ipv4_only":
        return [a for a in addresses if a[0] == socket.AF_INET]
    if preference == "ipv6_only":
        return [a for a in addresses if a[0] == socket.AF_INET6]
    if not addresses:
        return []
    first = socket.AF_INET if preference == "prefer_ipv4" else addresses[0][0]
    primary = [a for a in addresses if a[0] == first]
    secondary = [a for a in addresses if a[0] != first]
    ordered = []
    for index in range(max(len(primary), len(secondary))):
        ordered.extend(group[index] for group in (primary, secondary) if index < len(group))
    return ordered


def _select_wait(socks, timeout):
    """The sockets whose non-blocking connect completed (success or error) within timeout."""
    with selectors.DefaultSelector() as selector:
        for sock in socks:
            selector.register(sock, selectors.EVENT_WRITE)
        return [key.fileobj for key, _ in selector.select(max(0.0, timeout))]


def _close(sock):
    try:
        sock.close()
    except OSError:
        pass


def race(
    addresses: Iterable[Address],
    deadline: float,
    *,
    attempt_delay: float = ATTEMPT_DELAY_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    socket_factory: Callable[..., socket.socket] = socket.socket,
    wait: Callable[[list[socket.socket], float], Iterable[socket.socket]] = _select_wait,
) -> tuple[socket.socket, int]:
    """Race ``addresses`` (already ordered) until ``deadline``; return ``(sock, family)``.

    The winner is returned in blocking mode with no timeout set (the caller sets one);
    every other socket opened here is closed before this returns or raises."""
    queue = list(addresses)
    pending = {}
    last_error = None
    next_start = clock()
    tried = set()  # family names attempted, tagged on a failure (ADR 0235)
    try:
        while True:
            now = clock()
            if now >= deadline:
                raise mark(TimeoutError("connection_deadline"), "connect", families=tried)
            if queue and (not pending or now >= next_start):
                family, sockaddr = queue.pop(0)
                tried.add(FAMILY_NAMES.get(family, "other"))
                try:
                    sock = socket_factory(family, socket.SOCK_STREAM)
                except OSError as error:
                    last_error, next_start = error, now
                    continue
                try:
                    sock.setblocking(False)
                    code = sock.connect_ex(sockaddr)
                except OSError as error:
                    _close(sock)
                    last_error, next_start = error, now
                    continue
                if code == 0:
                    sock.setblocking(True)
                    return sock, family
                if code not in _IN_PROGRESS:
                    _close(sock)
                    last_error, next_start = OSError(code, os.strerror(code)), now
                    continue
                pending[sock] = family
                next_start = now + attempt_delay
                continue
            if not pending:
                raise mark(
                    last_error or OSError(errno.EHOSTUNREACH, "no_address_for_family"),
                    "connect",
                    families=tried,
                )
            budget = deadline - now
            if queue:
                budget = min(budget, next_start - now)
            for sock in wait(list(pending), budget):
                family = pending.pop(sock)
                try:
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                except OSError as error:
                    code, last_error = None, error
                if code == 0:
                    sock.setblocking(True)
                    return sock, family
                _close(sock)
                if code is not None:
                    last_error = OSError(code, os.strerror(code))
                next_start = clock()  # a failed attempt starts the next one at once
    finally:
        for sock in pending:
            _close(sock)


def connect_within(
    host: str,
    port: int,
    deadline: float,
    *,
    preference: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    **race_options: Any,
) -> tuple[socket.socket, str]:
    """Resolve and race ``host:port`` with everything done by the monotonic ``deadline``.

    Returns ``(sock, family_name)`` with family_name ``"ipv4"`` or ``"ipv6"``."""
    if clock() >= deadline:
        raise TimeoutError("connection_deadline")
    preference = configured_preference() if preference is None else preference
    if preference not in PREFERENCES:
        raise AddressFamilyConfigError("address_family_preference_invalid")
    try:
        found = resolve(host, port, deadline - clock())
    except (OSError, TimeoutError) as error:
        mark(error, "resolve")  # tags this same exception, so re-raise it unchained
        raise
    addresses = order(found, preference)
    if not addresses:
        raise mark(OSError(errno.EHOSTUNREACH, "no_address_for_family"), "connect")
    try:
        sock, family = race(addresses, deadline, clock=clock, **race_options)
    except OSError as error:
        mark(error, "connect")
        raise
    return sock, FAMILY_NAMES[family]


def create_connection(
    address: tuple[str, int],
    timeout: Any = None,  # seconds, None or socket's private "use the default" sentinel
    source_address: tuple[str, int] | None = None,
    *args: Any,
    **kwargs: Any,
) -> socket.socket:
    """Drop-in for ``http.client``'s ``_create_connection``: the whole connect (DNS
    included) within ``timeout`` seconds, families raced. ``source_address`` is not
    supported (no caller here binds one)."""
    if source_address is not None:
        raise OSError(errno.EINVAL, "source_address_unsupported")
    if timeout is None or timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        timeout = 10.0
    host, port = address
    sock, _ = connect_within(host, port, time.monotonic() + timeout)
    sock.settimeout(timeout)
    return sock


def bounded(connection: Any) -> Any:
    """Make an ``http.client.HTTP(S)Connection`` connect through ``create_connection``."""
    connection._create_connection = create_connection
    return connection
