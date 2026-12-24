"""Does anything that happens after session *t* change what was built for sessions up to *t*?

``check_invariance(before, after, through)`` builds universes and features from both panels and
compares them bit for bit. ``with_future_events`` makes the ``after`` panel the hard way: every
name splits, pays a dividend, has its past restated and has a split entered late, all known only
after *t*.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from ._common import PanelRefused, canonical_bytes, utc_text
from .features import build_batch
from .panel import Panel, SessionStamp
from .pit import DAILY, PitRow
from .universe import build_universes

_MISSING = "<absent>"
_EVENTS = {"split": "1:2", "dividend": 0.01, "dividend_type": "CD"}
_RESTATED = ("open", "high", "low", "close", "volume", "volume.provisional")

Builder = Callable[[Panel, list[str]], Mapping[str, list[dict[str, Any]]]]


@dataclass(frozen=True)
class Mismatch:
    session: str
    entity: str
    field: str
    before: Any
    after: Any

    def to_json(self) -> dict[str, Any]:
        return {
            "session": self.session,
            "entity": self.entity,
            "field": self.field,
            "before": self.before,
            "after": self.after,
        }


@dataclass(frozen=True)
class InvarianceReport:
    through: str
    sessions_checked: int
    rows_checked: int
    mismatches: tuple[Mismatch, ...]
    data_label: str | None = None

    @property
    def passed(self) -> bool:
        return not self.mismatches

    def to_json(self, max_listed: int = 50) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": "pass" if self.passed else "fail",
            "through": self.through,
            "sessions_checked": self.sessions_checked,
            "rows_checked": self.rows_checked,
            "mismatch_count": len(self.mismatches),
        }
        if self.data_label is not None:
            out["data_label"] = self.data_label
        if self.mismatches:
            out["mismatches"] = [item.to_json() for item in self.mismatches[:max_listed]]
        return out


def with_future_events(panel: Panel, session: str) -> Panel:
    """``panel`` with adverse releases for every priced name, none knowable at ``session``'s
    decision time: a split and a dividend on the next session, a restatement of ``session``'s
    prices and volume by half, and a split dated ``session`` itself but entered later."""
    index = panel.index(session)
    added: tuple[SessionStamp, ...] = ()
    if index + 1 < len(panel.stamps):
        following = panel.stamps[index + 1]
    else:
        last = panel.stamps[index]
        day = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
        following = SessionStamp(day, last.decision_time + timedelta(days=1))
        added = (following,)
    releases: dict[Any, int] = {}
    for row in panel.rows:
        releases[row.key] = max(releases.get(row.key, 0), row.release)
    view = panel.view(session)
    extra: list[PitRow] = []

    def release(entity: str, field: str, day: str, value: Any) -> None:
        event_time = f"{day}T00:00:00Z"
        number = releases.get((entity, field, event_time, DAILY), 0) + 1
        extra.append(
            PitRow(
                entity=entity,
                field=field,
                event_time=event_time,
                known_at=utc_text(following.decision_time),
                value=value,
                dimension=DAILY,
                release=number,
            )
        )

    for entity in view.rows.entities("close", session):
        for suffix in ("", ".provisional"):
            for field, value in _EVENTS.items():
                release(entity, field + suffix, following.session, value)
            release(entity, "split" + suffix, session, "1:3")
        for field in _RESTATED:
            held = view.number(entity, field, session)
            if held is not None:
                release(entity, field, session, held / 2)
    return panel.with_rows(extra, stamps=added, as_of=max(panel.as_of, following.decision_time))


def check_invariance(
    before: Panel, after: Panel, through: str, *, builder: Builder = build_batch
) -> InvarianceReport:
    """Compare universes and feature rows for every session up to ``through``.

    The two panels must have the same sessions and decision times up to there. ``builder`` is the
    feature builder under test."""
    end = before.index(through) + 1
    if before.stamps[:end] != after.stamps[:end]:
        raise PanelRefused(
            "calendar_mismatch", f"the panels' sessions up to {through} are not the same"
        )
    sessions = list(before.sessions[:end])
    found: list[Mismatch] = []
    checked = 0

    def compare(session: str, old: dict[str, dict], new: dict[str, dict], prefix: str) -> None:
        for entity in sorted(set(old) | set(new)):
            left, right = old.get(entity), new.get(entity)
            if left is None or right is None:
                states = [_MISSING if side is None else "present" for side in (left, right)]
                found.append(Mismatch(session, entity, f"{prefix}member", *states))
                continue
            for name in sorted(set(left) | set(right)):
                values = left.get(name, _MISSING), right.get(name, _MISSING)
                # Canonical bytes: 0.0 and -0.0, or 1 and 1.0, are not the same bits.
                if canonical_bytes(values[0]) != canonical_bytes(values[1]):
                    found.append(Mismatch(session, entity, f"{prefix}{name}", *values))

    universes = [build_universes(panel, sessions) for panel in (before, after)]
    features = [builder(panel, sessions) for panel in (before, after)]
    for session in sessions:
        old, new = (
            {m["entity"]: m for m in side[session].to_json()["members"]} for side in universes
        )
        compare(session, old, new, "universe.")
        if set(old) == set(new) and universes[0][session].names != universes[1][session].names:
            found.append(Mismatch(session, "*", "universe.order", list(old), list(new)))
        old, new = ({row["entity"]: row for row in side[session]} for side in features)
        checked += len(old)
        compare(session, old, new, "")
    return InvarianceReport(
        through, len(sessions), checked, tuple(found), before.label or after.label
    )


def check_future_events(panel: Panel, through: str, **options: Any) -> InvarianceReport:
    """The panel cut at ``through``, against all of it with :func:`with_future_events` added."""
    return check_invariance(
        panel.truncated(through), with_future_events(panel, through), through, **options
    )
