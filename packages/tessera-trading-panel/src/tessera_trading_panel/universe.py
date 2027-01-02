"""Universe membership and weights from trailing dollar volume.

Session *t*'s universe is built from the view at *t*'s decision time, so later sessions,
delistings and corporate actions cannot change it. A name is eligible when it printed a price on
*t* itself. That one rule keeps a delisted name in every session it traded, its last included,
without ever consulting a list of survivors; and it leaves a halted name out only while it is
halted. Dollar volume is raw close times raw volume of the same day, which a split leaves alone.

**Weights are not market-cap weights.** ``weighting_policy="dollar_volume"`` weighs each member by
its mean trailing dollar volume, which favours heavily traded names over large ones. ``"equal"``
gives every member the same weight. Both choose the same members, by dollar volume. There is no
point-in-time market cap here, so ``"market_cap"`` is refused.

**Security types** are filtered when the panel, or the caller, says what each entity is. By default
only common stock is then kept; ETFs, ETNs, depositary receipts, funds, preferreds, warrants, units
and rights are left out and counted, and so is a name of unknown type. Without that metadata
nothing is filtered, unless the rule asks for a filter: then it is refused
(``security_types_missing``) instead of running without one. See ``security_types``.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from ._common import PanelRefused, positive_int
from .panel import Panel, SessionView
from .returns_view import replay_fields
from .security_types import (
    ALL_TYPES,
    COMMON_EQUITY_ONLY,
    COMMON_STOCK,
    CUSTOM,
    POLICIES,
    UNKNOWN,
    UNKNOWN_ACTIONS,
    SecurityTypeAudit,
    SecurityTypeFilter,
    check_security_types,
    normalize_security_type,
    type_names,
)

DEFAULT_SIZE = 500
DOLLAR_VOLUME = "dollar_volume"
EQUAL = "equal"
WEIGHTING_POLICIES = (DOLLAR_VOLUME, EQUAL)


@dataclass(frozen=True)
class UniverseRule:
    """The ``size`` names with the highest mean dollar volume over their latest ``window``
    observed sessions, looking back at most ``lookback`` sessions (settled volume arrives about
    28 days late) and needing ``min_observations`` of them.

    ``weighting_policy`` is the members' (benchmark) weights. ``security_type_policy`` is
    ``common_equity_only`` or ``all``; unset, it is the first when security types are known and no
    filter when they are not. ``allowed_security_types`` replaces the policy with a list;
    ``excluded_security_types`` takes types away from whichever is in force, so to drop only ETFs
    use it with the policy ``all``. ``unknown_security_type`` says what happens to a name whose
    type is missing or not recognised: ``exclude``, ``include`` or ``refuse``. Unset, it is
    ``include`` under the policy ``all`` and ``exclude`` otherwise."""

    size: int = DEFAULT_SIZE
    window: int = 20
    min_observations: int = 5
    lookback: int = 60
    weighting_policy: str = DOLLAR_VOLUME
    security_type_policy: str | None = None
    allowed_security_types: tuple[str, ...] | None = None
    excluded_security_types: tuple[str, ...] = ()
    unknown_security_type: str | None = None

    def __post_init__(self) -> None:
        for name in ("size", "window", "min_observations", "lookback"):
            positive_int(getattr(self, name), name)
        if not self.min_observations <= self.window <= self.lookback:
            raise PanelRefused("parameter_invalid", "needs min_observations <= window <= lookback")
        for name, choices in (
            ("weighting_policy", WEIGHTING_POLICIES),
            ("security_type_policy", (None, *POLICIES)),
            ("unknown_security_type", (None, *UNKNOWN_ACTIONS)),
        ):
            if getattr(self, name) not in choices:
                listed = ", ".join(choice for choice in choices if choice)
                raise PanelRefused("parameter_invalid", f"{name} must be one of {listed}")
        excluded = type_names(self.excluded_security_types, "excluded_security_types")
        object.__setattr__(self, "excluded_security_types", excluded)
        if self.allowed_security_types is None:
            return
        allowed = type_names(self.allowed_security_types, "allowed_security_types")
        object.__setattr__(self, "allowed_security_types", allowed)
        if not allowed or set(allowed) & set(excluded):
            raise PanelRefused(
                "parameter_invalid", "allowed_security_types must name types that are not excluded"
            )
        if self.security_type_policy is not None:
            raise PanelRefused(
                "parameter_invalid", "give security_type_policy or allowed_security_types, not both"
            )

    def type_filter(self, known: bool) -> SecurityTypeFilter | None:
        """The filter in force; ``known`` says whether there are security types to apply it to.
        ``None`` is the unfiltered default without them."""
        policy, allowed = self.security_type_policy, self.allowed_security_types
        if not known:
            unset = policy is None and allowed is None and self.unknown_security_type is None
            if unset and not self.excluded_security_types:
                return None
            if policy != ALL_TYPES or self.excluded_security_types:
                raise PanelRefused(
                    "security_types_missing",
                    "the universe rule filters by security type, but no security types were given",
                )
        if allowed is not None:
            policy = CUSTOM
        elif policy != ALL_TYPES:
            policy, allowed = COMMON_EQUITY_ONLY, (COMMON_STOCK,)
        unknown = self.unknown_security_type or ("include" if policy == ALL_TYPES else "exclude")
        return SecurityTypeFilter(policy, allowed, self.excluded_security_types, unknown)


@dataclass(frozen=True)
class Member:
    entity: str
    dollar_volume: float
    weight: float


@dataclass(frozen=True)
class Universe:
    """Members by descending dollar volume; weights sum to one. ``weighting_policy`` names what
    they are proportional to, and ``security_types`` counts the names its filter left out."""

    session: str
    members: tuple[Member, ...]
    data_label: str | None = None
    weighting_policy: str = DOLLAR_VOLUME
    security_types: SecurityTypeAudit = field(default_factory=SecurityTypeAudit)

    @property
    def security_type_policy(self) -> str:
        """``common_equity_only``, ``all``, ``custom`` or ``not_applied``."""
        return self.security_types.policy

    @property
    def excluded_by_security_type(self) -> dict[str, int]:
        return dict(self.security_types.excluded_counts)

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
            "weighting_policy": self.weighting_policy,
            **self.security_types.to_json(),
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


def universe_at(
    view: SessionView, rule: UniverseRule, security_types: Mapping[str, str] | None = None
) -> Universe:
    """The view's universe. ``security_types`` (entity to vendor type) replaces the panel's own."""
    types = view.security_types if security_types is None else check_security_types(security_types)
    wanted = rule.type_filter(types is not None)
    removed: Counter[str] = Counter()
    ranked = []
    for entity in view.rows.entities("close", view.session):
        level = trailing_dollar_volume(view, entity, rule)
        if level is None or level <= 0:
            continue
        if wanted is not None and types is not None:
            kind = normalize_security_type(types.get(entity))
            if not wanted.keeps(kind):
                if wanted.unknown == "refuse" and kind == UNKNOWN:
                    raise PanelRefused(
                        "security_type_unknown", f"{entity} has no known type on {view.session}"
                    )
                removed[kind] += 1
                continue
        ranked.append((-level, entity))
    chosen = sorted(ranked)[: rule.size]
    total = math.fsum(-level for level, _ in chosen)
    equal = rule.weighting_policy == EQUAL
    return Universe(
        view.session,
        tuple(
            Member(entity, -level, 1 / len(chosen) if equal else -level / total)
            for level, entity in chosen
        ),
        view.label,
        rule.weighting_policy,
        SecurityTypeAudit(wanted, tuple(sorted(removed.items()))),
    )


def build_universes(
    panel: Panel,
    sessions: Iterable[str] | None = None,
    rule: UniverseRule | None = None,
    security_types: Mapping[str, str] | None = None,
) -> dict[str, Universe]:
    """One universe per session (default: every session), each from its own view."""
    wanted = panel.sessions if sessions is None else sessions
    chosen = rule_for(panel, rule)
    return {view.session: universe_at(view, chosen, security_types) for view in panel.sweep(wanted)}
