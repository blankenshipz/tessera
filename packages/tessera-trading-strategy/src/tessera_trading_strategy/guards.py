"""Two limits around the book's own risk guard, and the kill switch they engage.

The book's ``GuardLimits`` cover positions, gross, losses and price shocks. They cover neither
old inputs nor runaway trading, so this guard checks first:

* ``max_input_age_sessions``: how old the inputs behind the period may be. An unknown age is a
  breach (``input_age_unknown``), never a pass;
* ``max_period_turnover``: how much one proposal may trade. The build of a new book from cash is
  exempt, because it is large by nature; the caller says when that is.

A proposal that is not a set of long-only weights summing to at most one is a breach too
(``invalid_proposal``): the book's guard would raise on it.

Any of these blocks every trade of the period and engages the :class:`KillSwitch`, which stays on
until the caller starts a new one. While it is on, nothing trades, not even a cut by the book's
guard: a cut computed from inputs that failed a check is not safer. If none fires, the book's guard
runs unchanged. Its own interventions are reported but do not engage the switch.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

from tessera_trading.turnover import TurnoverConvention, turnover_between
from tessera_trading_book import GuardLimits, GuardOutput, GuardState, apply_guard

from .errors import StrategyError

INVALID_GUARD_LIMITS = "invalid_guard_limits"

# Reasons. The first two are also the names of the limits.
MAX_INPUT_AGE = "max_input_age_sessions"
MAX_PERIOD_TURNOVER = "max_period_turnover"
INPUT_AGE_UNKNOWN = "input_age_unknown"
INVALID_PROPOSAL = "invalid_proposal"

_TOLERANCE = 1e-9


def _is_amount(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


@dataclass(frozen=True)
class StrategyLimits:
    """Fixed before the run. The two limits have no default. ``max_period_turnover`` is in
    ``turnover_convention``: a full switch is 1.0 in half-sum and 2.0 in sum-abs."""

    max_input_age_sessions: float
    max_period_turnover: float
    book: GuardLimits = field(default_factory=GuardLimits)
    turnover_convention: TurnoverConvention = TurnoverConvention.HALF_SUM

    def __post_init__(self) -> None:
        for name in (MAX_INPUT_AGE, MAX_PERIOD_TURNOVER):
            if not _is_amount(getattr(self, name)):
                raise StrategyError(
                    INVALID_GUARD_LIMITS, f"{name} must be a finite number, not negative"
                )
        object.__setattr__(
            self, "turnover_convention", TurnoverConvention(self.turnover_convention)
        )


@dataclass(frozen=True)
class Engagement:
    """The breach that engaged the switch."""

    period: str
    reasons: tuple[str, ...]


class KillSwitch:
    """Off until a breach engages it, then on for good. There is no reset: trading again after a
    breach is an operator's decision, made by starting a new switch."""

    def __init__(self) -> None:
        self.engagement: Engagement | None = None

    @property
    def engaged(self) -> bool:
        return self.engagement is not None

    def engage(self, period: str, reasons: tuple[str, ...]) -> None:
        """Later calls keep the first engagement."""
        if self.engagement is None:
            self.engagement = Engagement(period, reasons)


@dataclass(frozen=True)
class StrategyGuardOutput:
    """``reasons`` are this period's breaches and the book guard's interventions; it is empty in
    a period that is blocked only because the switch was already on. ``book_output`` is None when
    the book's guard did not run."""

    period: str
    weights: Mapping[str, float]
    reasons: tuple[str, ...]
    blocked: bool
    input_age_sessions: float | None
    turnover: float | None
    book_output: GuardOutput | None


def _valid_weights(weights: Mapping[str, float]) -> bool:
    values = weights.values()
    return all(_is_amount(w) for w in values) and math.fsum(values) <= 1.0 + _TOLERANCE


def apply_strategy_guard(
    *,
    period: str,
    positions: Mapping[str, float],
    prices: Mapping[str, float | None],
    previous_prices: Mapping[str, float],
    limits: StrategyLimits,
    state: GuardState,
    kill_switch: KillSwitch,
    input_age_sessions: float | None,
    proposed: Mapping[str, float] | None = None,
    building: bool = False,
) -> tuple[StrategyGuardOutput, GuardState]:
    """Check ``proposed`` or, between plans, ``positions``. The arguments shared with the book's
    ``apply_guard`` mean the same. ``building`` marks the first build of a book from cash."""
    breaches = []
    if input_age_sessions is None:
        breaches.append(INPUT_AGE_UNKNOWN)
    elif not input_age_sessions <= limits.max_input_age_sessions:  # NaN is a breach
        breaches.append(MAX_INPUT_AGE)

    turnover = None
    if proposed is not None:
        if not _valid_weights(proposed):
            breaches.append(INVALID_PROPOSAL)
        try:
            turnover = turnover_between(positions, proposed, limits.turnover_convention)
        except ValueError:  # a weight that is no finite number: already an invalid proposal
            pass
        if (
            turnover is not None
            and not building
            and turnover > limits.max_period_turnover + _TOLERANCE
        ):
            breaches.append(MAX_PERIOD_TURNOVER)

    reasons = tuple(breaches)
    if reasons:
        kill_switch.engage(period, reasons)
    if kill_switch.engaged:
        held = dict(positions)
        return (
            StrategyGuardOutput(period, held, reasons, True, input_age_sessions, turnover, None),
            state,
        )

    output, state = apply_guard(
        period=period,
        positions=positions,
        prices=prices,
        previous_prices=previous_prices,
        limits=limits.book,
        state=state,
        proposed=proposed,
    )
    found = {code for record in output.interventions for code in record.reason.split("+")}
    return (
        StrategyGuardOutput(
            period,
            output.weights,
            tuple(sorted(found)),
            False,
            input_age_sessions,
            turnover,
            output,
        ),
        state,
    )
