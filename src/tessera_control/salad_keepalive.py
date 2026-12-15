"""Kept-open HTTPS connection for the guardian loop thread's Salad GETs (v0.150.0).

One ``ProviderSession`` per guardian service keeps a single TLS connection open between the
loop thread's GETs, so a poll does not pay a DNS lookup, connect race and TLS handshake every
time. Nothing else changes: every request keeps its own total deadline from its start (a
reconnect included), certificate and hostname checks are the default HTTPS context's, and the
credential header is built per request by the transport and never stored here.

The session is bound to the first thread that acquires it. Any other thread (the post-stop
events read, the exit watch and the container-log read run on daemon threads) is refused and
uses a fresh connection, as before. POST and DELETE never reach the session (the transport
decides), so an ambiguous POST on a stale kept socket cannot happen.
"""

from __future__ import annotations

import threading
import time

from . import salad_presend
from .salad_http import HOST, BoundedHTTPSConnection, _shutdown

# Salad documents no keep-alive timeout, so the idle bound is a guess; a wrong guess costs one
# stale-connection resend inside the same deadline (the transport's stale retry).
IDLE_SECONDS = 30.0
MAX_AGE_SECONDS = 600.0
MAX_REQUESTS = 1000


class KeptHTTPSConnection(BoundedHTTPSConnection):
    """A ``BoundedHTTPSConnection`` whose deadline is set per request by ``arm``.

    ``arm(deadline)`` makes ``deadline`` (a monotonic time) this request's end: a connect
    runs under it, as today, and a fresh watchdog shuts the current socket down at it.
    ``disarm`` cancels the watchdog between requests."""

    def __init__(self, host, *, port=443, timeout, context=None):
        super().__init__(host, port=port, timeout=timeout)
        if context is not None:
            self._context = context  # isolated tests only (a local certificate authority)

    def arm(self, deadline):
        self.disarm()
        self._deadline = deadline
        if self.sock is not None:
            self._watchdog = threading.Timer(self._left(), _shutdown, (self.sock,))
            self._watchdog.daemon = True
            salad_presend.start_thread(self._watchdog)

    def disarm(self):
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None


def _close(connection):
    try:
        connection.close()
    except Exception:
        pass


class ProviderSession:
    """One kept-open connection, owned by the thread that first acquires it."""

    def __init__(
        self,
        *,
        connection_factory=KeptHTTPSConnection,
        clock=time.monotonic,
        idle_seconds=IDLE_SECONDS,
        max_age_seconds=MAX_AGE_SECONDS,
        max_requests=MAX_REQUESTS,
        replaces=BoundedHTTPSConnection,
    ):
        # ``replaces``: the transport connection factory this session stands in for. A
        # transport built with any other factory (an isolated test's fake) never uses it.
        self.replaces = replaces
        self._factory, self._clock = connection_factory, clock
        self._idle, self._max_age, self._max_requests = idle_seconds, max_age_seconds, max_requests
        self._lock = threading.Lock()
        self._owner = None
        self._connection = None
        self._opened_at = self._released_at = 0.0
        self._requests = 0
        self._in_flight = False

    def bind(self):
        """Make the calling thread the owner (the guardian's loop thread calls this in
        ``serve`` before its first pass). False when another thread already owns it."""
        with self._lock:
            if self._owner is None:
                self._owner = threading.get_ident()
            return self._owner == threading.get_ident()

    def usable(self):
        """True on the owning thread (or before any thread owns it); False on every other."""
        owner = self._owner
        return owner is None or owner == threading.get_ident()

    def acquire(self, deadline):
        """``(connection, reused)`` for one request ending at ``deadline``, or None when the
        calling thread does not own the session (the caller then opens a fresh connection).

        The open connection is reused unless idle past the idle bound, older than the age
        bound, past the request bound, or still marked in flight (a request whose release
        never ran, e.g. an asynchronous alarm: never trust it); otherwise it is closed and a
        new, unconnected one returned. Marks the session in flight."""
        with self._lock:
            if self._owner is None:
                self._owner = threading.get_ident()
            elif self._owner != threading.get_ident():
                return None
        now = self._clock()
        connection, reused = self._connection, False
        if connection is not None and (
            self._in_flight
            or getattr(connection, "sock", None) is None
            or now - self._released_at > self._idle
            or now - self._opened_at > self._max_age
            or self._requests >= self._max_requests
        ):
            self.discard()
            connection = None
        if connection is None:
            left = max(deadline - time.monotonic(), 0.001)
            connection = self._factory(HOST, port=443, timeout=left)
            self._connection, self._opened_at, self._requests = connection, now, 0
        else:
            reused = True
        self._in_flight = True
        self._requests += 1
        arm = getattr(connection, "arm", None)
        if callable(arm):
            arm(deadline)
        return connection, reused

    def release(self, connection, reusable):
        """End the request: keep ``connection`` only when ``reusable`` and it is this
        session's; close it otherwise."""
        if connection is not self._connection:
            _close(connection)
            return
        disarm = getattr(connection, "disarm", None)
        if reusable and callable(disarm):
            try:
                disarm()
            except Exception:
                reusable = False
        if reusable and getattr(connection, "sock", None) is not None:
            self._released_at = self._clock()
            self._in_flight = False
        else:
            self.discard()

    def discard(self):
        """Close and forget the connection. Safe in any state, from any thread."""
        connection, self._connection = self._connection, None
        self._in_flight = False
        self._requests = 0
        if connection is not None:
            _close(connection)
