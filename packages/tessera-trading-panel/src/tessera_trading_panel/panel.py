"""The panel: a session calendar with decision times, plus every release known at the cut.

A session's ``decision_time`` is the instant its closing rows are known and the decision for the
next session is made. ``Panel.view(session)`` is the only way the builders read rows: it holds
the sessions up to that one and the releases known by its decision time, and nothing else.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from typing import Any

from ._common import (
    PanelRefused,
    canonical_bytes,
    check_day,
    digest,
    finite,
    parse_utc,
    positive_int,
    utc_text,
)
from .corrections import corrected_days
from .pit import AsOfView, Key, PitRow, ambiguous, as_of_view
from .security_types import check_security_types

PANEL_VERSION = "tessera-trading-panel-v1"
REPLAY_POLICIES = ("strict_settled", "provisional_events", "provisional_all")
_REQUIRED = {"version", "as_of", "replay_policy", "sessions", "sources", "rows"}
_OPTIONAL = {"label", "universe_size", "truth", "security_types"}


def check_policy(policy: str) -> str:
    if policy not in REPLAY_POLICIES:
        raise PanelRefused(
            "replay_policy_unknown", f"{policy!r} is not one of {', '.join(REPLAY_POLICIES)}"
        )
    return policy


@dataclass(frozen=True)
class SessionStamp:
    session: str
    decision_time: datetime

    def __post_init__(self) -> None:
        check_day(self.session)
        object.__setattr__(self, "decision_time", parse_utc(self.decision_time, "decision_time"))

    def to_json(self) -> dict[str, str]:
        return {"session": self.session, "decision_time": utc_text(self.decision_time)}


@dataclass(frozen=True)
class SessionView:
    """What is knowable about the sessions up to ``session`` at ``rows.decision_time``."""

    stamps: tuple[SessionStamp, ...]
    rows: AsOfView
    replay_policy: str
    label: str | None = None  # the panel's own
    security_types: Mapping[str, str] | None = None  # the panel's own, not point-in-time

    @property
    def session(self) -> str:
        return self.stamps[-1].session

    @property
    def decision_time(self) -> datetime:
        return self.rows.decision_time

    @cached_property
    def position(self) -> dict[str, int]:
        return {stamp.session: index for index, stamp in enumerate(self.stamps)}

    @cached_property
    def corrected(self) -> Mapping[tuple[str, str], Any]:
        """The event cells in force on every ``(entity, day)`` a manifest correction names."""
        return corrected_days(self.rows, provisional=self.replay_policy != "strict_settled")

    def index(self, session: str) -> int:
        try:
            return self.position[session]
        except KeyError:
            raise PanelRefused(
                "session_not_in_view", f"{session} is not a session up to {self.session}"
            ) from None

    def number(self, entity: str, field: str, session: str) -> float | None:
        self.index(session)
        value = self.rows.value(entity, field, session)
        return None if value is None else finite(value, f"{entity} {field} {session}")

    def text(self, entity: str, field: str, session: str) -> str | None:
        self.index(session)
        value = self.rows.value(entity, field, session)
        if value is not None and not isinstance(value, str):
            raise PanelRefused("value_invalid", f"{entity} {field} {session} is not text")
        return value


@dataclass(frozen=True)
class Panel:
    """``rows`` may be dated rows in any form ``PitRow.of`` reads; they are stored sorted.

    ``label`` marks data that is not market data (``synthetic``) and ``truth`` holds what a
    synthetic generator planted; no builder reads either to compute a value.

    ``security_types`` maps entities to the vendor's type label. It has no ``known_at``: it is what
    was last known, and only the universe's security-type filter reads it."""

    stamps: tuple[SessionStamp, ...]
    rows: tuple[PitRow, ...]
    as_of: datetime
    replay_policy: str
    sources: tuple[Mapping[str, Any], ...]
    label: str | None = None
    universe_size: int | None = None
    truth: Mapping[str, Any] | None = None
    security_types: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        check_policy(self.replay_policy)
        stamps = tuple(self.stamps)
        cut = parse_utc(self.as_of, "as_of")
        if not stamps:
            raise PanelRefused("panel_malformed", "a panel needs at least one session")
        for before, after in zip(stamps, stamps[1:], strict=False):
            if before.session >= after.session or before.decision_time >= after.decision_time:
                raise PanelRefused(
                    "panel_malformed", f"sessions are not increasing at {after.session}"
                )
        if stamps[-1].decision_time > cut:
            raise PanelRefused("panel_malformed", "as_of is before the last decision time")
        if self.universe_size is not None:
            positive_int(self.universe_size, "universe_size")
        if self.security_types is not None:
            object.__setattr__(self, "security_types", check_security_types(self.security_types))
        rows = sorted((PitRow.of(row) for row in self.rows), key=lambda r: (r.key, r.order))
        kept: list[PitRow] = []
        for row in rows:
            if row.known > cut:
                raise PanelRefused(
                    "known_after_cut", f"{row.key} is known at {row.known_at}, after the cut"
                )
            if kept and kept[-1].key == row.key and kept[-1].order == row.order:
                if kept[-1] != row:
                    raise ambiguous(row)
                continue  # the same release twice
            kept.append(row)
        object.__setattr__(self, "stamps", stamps)
        object.__setattr__(self, "rows", tuple(kept))
        object.__setattr__(self, "as_of", cut)
        object.__setattr__(self, "sources", tuple(dict(source) for source in self.sources))

    # -- calendar --------------------------------------------------------------------------

    @cached_property
    def sessions(self) -> tuple[str, ...]:
        return tuple(stamp.session for stamp in self.stamps)

    @cached_property
    def _position(self) -> dict[str, int]:
        return {session: index for index, session in enumerate(self.sessions)}

    def index(self, session: str) -> int:
        try:
            return self._position[session]
        except (KeyError, TypeError):
            raise PanelRefused("session_unknown", f"{session!r} is not in the panel") from None

    def decision_time(self, session: str) -> datetime:
        return self.stamps[self.index(session)].decision_time

    # -- reads -----------------------------------------------------------------------------

    def view(self, session: str, at: str | datetime | None = None) -> SessionView:
        """Sessions up to ``session`` with the releases known by its decision time, or by ``at``
        (labels read their outcome window at a later time). ``at`` may not pass the cut."""
        index = self.index(session)
        moment = self.stamps[index].decision_time if at is None else parse_utc(at, "at")
        if moment > self.as_of:
            raise PanelRefused(
                "after_cut", f"{utc_text(moment)} is after the cut at {utc_text(self.as_of)}"
            )
        return SessionView(
            self.stamps[: index + 1],
            as_of_view(self.rows, moment),
            self.replay_policy,
            self.label,
            self.security_types,
        )

    @cached_property
    def _by_known(self) -> tuple[PitRow, ...]:
        return tuple(sorted(self.rows, key=lambda row: row.order))

    def sweep(self, sessions: Iterable[str]) -> Iterator[SessionView]:
        """The same views in calendar order, applying each release once as time advances. This
        shares no selection code with :meth:`view`, so their agreement is a real check."""
        indices = [self.index(session) for session in sessions]
        if len(set(indices)) != len(indices):
            raise PanelRefused("session_repeated", "a session is asked for twice")
        state: dict[Key, PitRow] = {}
        applied = 0
        for index in sorted(indices):
            moment = self.stamps[index].decision_time
            end = bisect_right(self._by_known, moment, key=lambda row: row.known)
            for row in self._by_known[applied:end]:
                state[row.key] = row
            applied = end
            yield SessionView(
                self.stamps[: index + 1],
                AsOfView(state, moment),
                self.replay_policy,
                self.label,
                self.security_types,
            )

    # -- derived panels --------------------------------------------------------------------

    def with_rows(
        self,
        rows: Iterable[Any],
        *,
        stamps: Iterable[SessionStamp] = (),
        as_of: str | datetime | None = None,
    ) -> Panel:
        """This panel with later releases (and sessions) appended."""
        return replace(
            self,
            stamps=(*self.stamps, *stamps),
            rows=(*self.rows, *(PitRow.of(row) for row in rows)),
            as_of=self.as_of if as_of is None else parse_utc(as_of, "as_of"),
        )

    def truncated(self, session: str) -> Panel:
        """The panel as cut at ``session``'s decision time. The planted truth is dropped: it
        describes sessions this panel no longer has."""
        index = self.index(session)
        moment = self.stamps[index].decision_time
        return replace(
            self,
            stamps=self.stamps[: index + 1],
            rows=tuple(row for row in self.rows if row.known <= moment),
            as_of=moment,
            truth=None,
        )

    # -- bytes -----------------------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": PANEL_VERSION,
            "as_of": utc_text(self.as_of),
            "replay_policy": self.replay_policy,
            "sessions": [stamp.to_json() for stamp in self.stamps],
            "sources": [dict(source) for source in self.sources],
            "rows": [row.to_json() for row in self.rows],
        }
        for name in sorted(_OPTIONAL):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        return out

    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())

    @property
    def digest(self) -> str:
        """sha256 of :meth:`canonical_bytes`."""
        return digest(self.to_json())

    @classmethod
    def from_json(cls, payload: Any) -> Panel:
        if not isinstance(payload, Mapping) or payload.get("version") != PANEL_VERSION:
            raise PanelRefused("panel_malformed", f"not a {PANEL_VERSION} object")
        if not set(payload) >= _REQUIRED or set(payload) - _REQUIRED - _OPTIONAL:
            raise PanelRefused("panel_malformed", "missing or unexpected top-level fields")
        try:
            stamps = tuple(
                SessionStamp(item["session"], item["decision_time"]) for item in payload["sessions"]
            )
            return cls(
                stamps=stamps,
                rows=tuple(PitRow.of(row) for row in payload["rows"]),
                as_of=payload["as_of"],
                replay_policy=payload["replay_policy"],
                sources=tuple(payload["sources"]),
                **{name: payload[name] for name in _OPTIONAL if name in payload},
            )
        except (TypeError, KeyError, AttributeError) as error:
            raise PanelRefused("panel_malformed", f"{type(error).__name__}: {error}") from None

    @classmethod
    def from_bytes(cls, content: bytes) -> Panel:
        try:
            payload = json.loads(content)
        except (ValueError, RecursionError):
            raise PanelRefused("panel_malformed", "not JSON") from None
        return cls.from_json(payload)
