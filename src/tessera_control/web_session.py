"""In-memory browser sessions for the web interface: cookie sessions, CSRF and login limits.

The control-plane bearer token lives only in this process. The browser holds an opaque session
ID; the store keeps just its SHA-256, so nothing here can be replayed as a cookie.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

CSRF_HEADER = "X-Tessera-Web-CSRF"
SECURE_COOKIE = "__Host-tessera_web"
PLAIN_COOKIE = "tessera_web"
MAX_SESSION_ID_CHARS = 128
MAX_TRACKED_PEERS = 1024


@dataclass
class Session:
    """One signed-in browser. Secrets are excluded from ``repr`` so they cannot reach a log."""

    key: str
    token: str = field(repr=False)
    csrf: str = field(repr=False)
    created: float
    last_seen: float


def _session_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()


def cookie_name(secure: bool) -> str:
    """The ``__Host-`` prefix is only valid on a Secure cookie."""
    return SECURE_COOKIE if secure else PLAIN_COOKIE


def csrf_matches(session: Session, presented: str | None) -> bool:
    """Compare the presented CSRF header with the session's token in constant time."""
    if presented is None:
        return False
    return hmac.compare_digest(session.csrf.encode(), presented.encode("utf-8", "replace"))


class SessionStore:
    """Sessions with idle and absolute expiry; the oldest is evicted at the maximum."""

    def __init__(
        self,
        ttl: float,
        idle: float,
        max_sessions: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl
        self.idle = idle
        self.max_sessions = max_sessions
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def __len__(self) -> int:
        self._prune()
        return len(self._sessions)

    def _expired(self, session: Session, now: float) -> bool:
        return now - session.created >= self.ttl or now - session.last_seen >= self.idle

    def _prune(self) -> None:
        now = self._clock()
        for key in [key for key, item in self._sessions.items() if self._expired(item, now)]:
            del self._sessions[key]

    def create(self, token: str) -> tuple[str, Session]:
        """Mint a session; the returned ID is the only copy of the cookie value."""
        self._prune()
        while len(self._sessions) >= self.max_sessions:
            oldest = min(self._sessions.values(), key=lambda item: item.created)
            del self._sessions[oldest.key]
        session_id = secrets.token_urlsafe(32)
        now = self._clock()
        session = Session(
            key=_session_key(session_id),
            token=token,
            csrf=secrets.token_urlsafe(32),
            created=now,
            last_seen=now,
        )
        self._sessions[session.key] = session
        return session_id, session

    def get(self, session_id: str | None) -> Session | None:
        """Return the live session for a cookie value and record the activity."""
        if not session_id or len(session_id) > MAX_SESSION_ID_CHARS:
            return None
        session = self._sessions.get(_session_key(session_id))
        if session is None:
            return None
        now = self._clock()
        if self._expired(session, now):
            self.revoke(session)
            return None
        session.last_seen = now
        return session

    def revoke(self, session: Session) -> None:
        self._sessions.pop(session.key, None)

    def clear(self) -> None:
        self._sessions.clear()


class LoginLimiter:
    """At most ``limit`` failed logins per peer in a sliding window.

    An attempt is counted before the upstream probe, so parallel guesses cannot outrun the
    limit; the caller releases it when the attempt turns out not to be a failure.
    """

    def __init__(
        self,
        limit: int = 5,
        window: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window = window
        self._clock = clock
        self._attempts: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        for peer, stamps in list(self._attempts.items()):
            live = [stamp for stamp in stamps if now - stamp < self.window]
            if live:
                self._attempts[peer] = live
            else:
                del self._attempts[peer]

    def reserve(self, peer: str) -> float | None:
        """Count one attempt and return its stamp, or None when the peer is over the limit."""
        now = self._clock()
        self._prune(now)
        stamps = self._attempts.get(peer, [])
        if len(stamps) >= self.limit:
            return None
        if peer not in self._attempts and len(self._attempts) >= MAX_TRACKED_PEERS:
            del self._attempts[next(iter(self._attempts))]
        self._attempts[peer] = [*stamps, now]
        return now

    def release(self, peer: str, stamp: float) -> None:
        stamps = self._attempts.get(peer)
        if stamps and stamp in stamps:
            stamps.remove(stamp)
