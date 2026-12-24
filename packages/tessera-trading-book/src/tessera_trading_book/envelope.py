"""The operating envelope: yes/no checks on inputs and market, with no model output.

A name-level failure drops that name and nothing else. A halted name, or one with an open
corporate action, cannot be traded, so a held one is frozen at its weight; one under the
liquidity floor can be sold, so it leaves the book. A system-level failure (stale inputs, thin
universe coverage, volatility outside the training range) switches the whole book to the
fallback. A configured check whose observation is missing fails.

The rules are a dated, versioned ``EnvelopeConfig`` with a digest. Only the 98% coverage default
is built in; a check without a threshold is reported as ``not_configured``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from ._canon import FrozenDict, digest, number, session, symbols
from .guard import FallbackMode, WindDownSchedule

CheckStatus = Literal["pass", "fail", "not_configured"]
NameReason = Literal["halted", "open_corporate_action", "no_dollar_volume", "below_liquidity_floor"]
UNTRADABLE_REASONS = frozenset({"halted", "open_corporate_action"})


@dataclass(frozen=True)
class LowOverlapRule:
    """Thresholds a plan names to switch the low-overlap check on. No defaults."""

    review_below: float
    hold_below: float

    def __post_init__(self) -> None:
        for name in ("review_below", "hold_below"):
            object.__setattr__(self, name, number(getattr(self, name), name, low=0.0, high=1.0))
        if self.hold_below > self.review_below:
            raise ValueError("hold_below may not be above review_below")


@dataclass(frozen=True)
class LowOverlapResult:
    enabled: bool
    overlap: float | None
    status: Literal["not_enabled", "normal", "low", "very_low"]
    action: Literal["proceed", "review", "hold"]


def check_name_overlap(
    holdings: Iterable[str], targets: Iterable[str], rule: LowOverlapRule | None = None
) -> LowOverlapResult:
    """How much of the current book the target names keep, graded. Off without a rule. The share
    is of held names; an empty book overlaps fully, since there is nothing to turn over.

    This compares symbols only. ``overlap_guard`` handles how far the market resembles the past."""
    if rule is None:
        return LowOverlapResult(False, None, "not_enabled", "proceed")
    held, wanted = symbols(holdings, "holdings"), symbols(targets, "targets")
    overlap = len(held & wanted) / len(held) if held else 1.0
    if overlap < rule.hold_below:
        return LowOverlapResult(True, overlap, "very_low", "hold")
    if overlap < rule.review_below:
        return LowOverlapResult(True, overlap, "low", "review")
    return LowOverlapResult(True, overlap, "normal", "proceed")


check_low_overlap = check_name_overlap  # the earlier name, kept for existing callers


@dataclass(frozen=True)
class EnvelopeConfig:
    """``effective_date`` is the first period the rules apply to; earlier ones are refused."""

    version: str
    effective_date: str
    min_coverage: float = 0.98
    max_input_age_sessions: float | None = None
    min_dollar_volume: float | None = None
    vol_min: float | None = None
    vol_max: float | None = None
    fallback_mode: FallbackMode = FallbackMode.HOLD
    wind_down: WindDownSchedule | None = None
    low_overlap: LowOverlapRule | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version:
            raise ValueError("version must be a non-empty string")
        session(self.effective_date, "effective_date")
        coverage = number(self.min_coverage, "min_coverage", low=0.0, high=1.0)
        object.__setattr__(self, "min_coverage", coverage)
        for name in ("max_input_age_sessions", "min_dollar_volume", "vol_min", "vol_max"):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, number(getattr(self, name), name, low=0.0))
        if (self.vol_min is None) != (self.vol_max is None):
            raise ValueError("vol_min and vol_max go together")
        if self.vol_min is not None and self.vol_min > self.vol_max:
            raise ValueError("vol_min may not be above vol_max")
        object.__setattr__(self, "fallback_mode", FallbackMode(self.fallback_mode))
        if (self.fallback_mode is FallbackMode.WIND_DOWN) != (self.wind_down is not None):
            raise ValueError("a wind_down schedule goes with fallback_mode wind_down only")

    def config_digest(self) -> str:
        return digest(self)


@dataclass(frozen=True)
class EnvelopeInputs:
    """What was observed for the period. ``covered`` names have usable inputs."""

    universe: Iterable[str]
    covered: Iterable[str]
    dollar_volume: Mapping[str, float]
    input_age_sessions: float | None = None
    market_volatility: float | None = None
    halted: Iterable[str] = ()
    open_corporate_actions: Iterable[str] = ()


@dataclass(frozen=True)
class SystemCheck:
    check: Literal["input_freshness", "universe_coverage", "market_volatility"]
    status: CheckStatus
    observed: float | None
    low: float | None = None
    high: float | None = None


@dataclass(frozen=True)
class EnvelopeReport:
    period: str
    config_version: str
    config_digest: str
    system_checks: tuple[SystemCheck, ...]
    name_failures: FrozenDict  # symbol -> tuple of reasons
    fallback: FallbackMode | None  # set when a system check failed

    @property
    def system_ok(self) -> bool:
        return self.fallback is None


def name_failures(
    names: Iterable[str],
    dollar_volume: Mapping[str, float],
    *,
    halted: Iterable[str] = (),
    open_corporate_actions: Iterable[str] = (),
    min_dollar_volume: float | None = None,
) -> FrozenDict:
    """``{symbol: reasons}`` for the names that may not be traded or held as usual."""
    halted = symbols(halted, "halted")
    actions = symbols(open_corporate_actions, "open_corporate_actions")
    failures: dict[str, tuple[NameReason, ...]] = {}
    for name in sorted(symbols(names, "names")):
        reasons: list[NameReason] = []
        if name in halted:
            reasons.append("halted")
        if name in actions:
            reasons.append("open_corporate_action")
        volume = number(dollar_volume.get(name, 0.0), f"dollar volume of {name!r}", low=0.0)
        if volume == 0.0:
            reasons.append("no_dollar_volume")
        elif min_dollar_volume is not None and volume < min_dollar_volume:
            reasons.append("below_liquidity_floor")
        if reasons:
            failures[name] = tuple(reasons)
    return FrozenDict(failures)


def _range_check(check, observed, low, high) -> SystemCheck:
    if low is None and high is None:
        return SystemCheck(check, "not_configured", observed)
    if observed is None:
        return SystemCheck(check, "fail", None, low, high)
    observed = number(observed, check, low=0.0)
    inside = (low is None or observed >= low) and (high is None or observed <= high)
    return SystemCheck(check, "pass" if inside else "fail", observed, low, high)


def check_envelope(
    config: EnvelopeConfig, inputs: EnvelopeInputs, period: str, *, held: Iterable[str] = ()
) -> EnvelopeReport:
    """Run every check for one period over the universe and any ``held`` name outside it."""
    if session(period) < config.effective_date:
        raise ValueError(
            f"envelope {config.version} takes effect {config.effective_date}, after {period}"
        )
    universe = symbols(inputs.universe, "universe")
    covered = symbols(inputs.covered, "covered") & universe
    share = len(covered) / len(universe) if universe else None
    checks = (
        _range_check(
            "input_freshness", inputs.input_age_sessions, None, config.max_input_age_sessions
        ),
        _range_check("universe_coverage", share, config.min_coverage, None),
        _range_check("market_volatility", inputs.market_volatility, config.vol_min, config.vol_max),
    )
    failures = name_failures(
        universe | symbols(held, "held"),
        inputs.dollar_volume,
        halted=inputs.halted,
        open_corporate_actions=inputs.open_corporate_actions,
        min_dollar_volume=config.min_dollar_volume,
    )
    failed = any(check.status == "fail" for check in checks)
    return EnvelopeReport(
        period=period,
        config_version=config.version,
        config_digest=config.config_digest(),
        system_checks=checks,
        name_failures=failures,
        fallback=config.fallback_mode if failed else None,
    )
