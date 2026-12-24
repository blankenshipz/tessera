"""Universe membership and weights from trailing dollar volume.

Session *t*'s universe is built from the view at *t*'s decision time, so later sessions,
delistings and corporate actions cannot change it. A name is eligible when it printed a price on
*t* itself. That one rule keeps a delisted name in every session it traded, its last included,
without ever consulting a list of survivors; and it leaves a halted name out only while it is
halted. Dollar volume is raw close times raw volume of the same day, which a split leaves alone.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from ._common import PanelRefused, positive_int
from .panel import Panel, SessionView
from .returns_view import replay_fields

DEFAULT_SIZE = 500


@dataclass(frozen=True)
class UniverseRule:
    """The ``size`` names with the highest mean dollar volume over their latest ``window``
    observed sessions, looking back at most ``lookback`` sessions (settled volume arrives about
    28 days late) and needing ``min_observations`` of them."""

    size: int = DEFAULT_SIZE
    window: int = 20
    min_observations: int = 5
    lookback: int = 60

    def __post_init__(self) -> None:
        for name in ("size", "window", "min_observations", "lookback"):
            positive_int(getattr(self, name), name)
        if not self.min_observations <= self.window <= self.lookback:
            raise PanelRefused("parameter_invalid", "needs min_observations <= window <= lookback")


@dataclass(frozen=True)
class Member:
    entity: str
    dollar_volume: float
    weight: float


@dataclass(frozen=True)
class Universe:
    """Members by descending dollar volume; weights sum to one."""

    session: str
    members: tuple[Member, ...]
    data_label: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(member.entity for member in self.members)

    @cached_property
    def weights(self) -> dict[str, float]:
        return {member.entity: member.weight for member in self.members}

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session": self.session,
            "members": [
                {"entity": m.entity, "dollar_volume": m.dollar_volume, "weight": m.weight}
                for m in self.members
            ],
        }
        if self.data_label is not None:
            out["data_label"] = self.data_label
        return out


def rule_for(panel: Panel, rule: UniverseRule | None) -> UniverseRule:
    """``rule``, or the default at the panel's own ``universe_size``."""
    return rule or UniverseRule(size=panel.universe_size or DEFAULT_SIZE)


def trailing_dollar_volume(view: SessionView, entity: str, rule: UniverseRule) -> float | None:
    """Mean raw close times raw volume over the latest observed sessions, or ``None``."""
    volume_field = replay_fields(view.replay_policy).volume
    found: list[float] = []
    for stamp in reversed(view.stamps[-rule.lookback :]):
        close = view.number(entity, "close", stamp.session)
        volume = view.number(entity, volume_field, stamp.session)
        if close is not None and volume is not None:
            found.append(close * volume)
            if len(found) == rule.window:
                break
    return math.fsum(found) / len(found) if len(found) >= rule.min_observations else None


def universe_at(view: SessionView, rule: UniverseRule) -> Universe:
    ranked = []
    for entity in view.rows.entities("close", view.session):
        level = trailing_dollar_volume(view, entity, rule)
        if level is not None and level > 0:
            ranked.append((-level, entity))
    chosen = sorted(ranked)[: rule.size]
    total = math.fsum(-level for level, _ in chosen)
    return Universe(
        view.session,
        tuple(Member(entity, -level, -level / total) for level, entity in chosen),
        view.label,
    )


def build_universes(
    panel: Panel, sessions: Iterable[str] | None = None, rule: UniverseRule | None = None
) -> dict[str, Universe]:
    """One universe per session (default: every session), each from its own view."""
    wanted = panel.sessions if sessions is None else sessions
    chosen = rule_for(panel, rule)
    return {view.session: universe_at(view, chosen) for view in panel.sweep(wanted)}
