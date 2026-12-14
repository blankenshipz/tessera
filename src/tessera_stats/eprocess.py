"""Always-valid e-process stop monitor (can stop, never promotes).

The monitor keeps a non-negative test martingale (an e-process) for the
hypothesis that the mean of a clipped series is at most zero. Ville's
inequality then gives a time-uniform false-stop bound: the chance that the
evidence ever reaches ``1 / alpha`` is at most ``alpha`` (Ville 1939;
Shafer and Vovk, *Game-Theoretic Foundations for Probability and Finance*,
2019; Ramdas, Grünwald, Vovk and Shafer, "Game-theoretic statistics and
safe anytime-valid inference", *Statistical Science* 38(4), 2023).

The construction is a discrete mixture of constant-bet capital processes on
observations mapped into ``[-1, 1]`` after clipping, which is the betting
approach of Waudby-Smith and Ramdas, "Estimating means of bounded random
variables by betting", *JRSS-B* 86(1), 2024. Because each factor is a
supermartingale under the null, so is the mixture. No assumption that days
are independent or identically distributed is required, only that the
conditional mean stays at most zero.

This monitor may stop a run. It must never be used to promote a candidate.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from tessera_stats._variance import as_floats, clip_observations

# Betting fractions in (0, 1). Each keeps 1 + λY ≥ 0 for Y in [-1, 1].
_DEFAULT_LAMBDAS = (0.05, 0.1, 0.2, 0.3, 0.5, 0.7, 0.9)


@dataclass(frozen=True)
class StopMonitorState:
    """Current evidence of the stop monitor.

    ``decision`` is ``"stop"`` or ``"continue"`` only. There is no promote
    outcome.
    """

    n_obs: int
    evidence: float
    threshold: float
    stopped: bool
    alpha: float

    @property
    def decision(self) -> str:
        return "stop" if self.stopped else "continue"


@dataclass
class StopMonitor:
    """Running e-process for H0: mean of the (clipped) series ≤ 0.

    ``clip_scale`` should be pre-fixed, typically from a walk-forward replay.
    Evidence starts at 1 and is multiplied at every step. The run stops when
    evidence reaches ``1 / alpha`` (20 when ``alpha`` is 0.05).
    """

    clip_scale: float
    alpha: float = 0.05
    clip_multiple: float = 4.0
    lambdas: tuple[float, ...] = _DEFAULT_LAMBDAS
    _wealth: list[float] = field(default_factory=list, init=False, repr=False)
    _n: int = field(default=0, init=False, repr=False)
    _stopped: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if not math.isfinite(self.clip_scale) or self.clip_scale <= 0.0:
            raise ValueError("clip_scale must be a positive finite number")
        if not 0.0 < self.alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        if not math.isfinite(self.clip_multiple) or self.clip_multiple <= 0.0:
            raise ValueError("clip_multiple must be a positive finite number")
        if not self.lambdas:
            raise ValueError("lambdas must be a non-empty sequence")
        for lam in self.lambdas:
            if not 0.0 < lam < 1.0:
                raise ValueError("each betting fraction must be in (0, 1)")
        object.__setattr__(self, "_wealth", [1.0 / len(self.lambdas) for _ in self.lambdas])
        object.__setattr__(self, "_n", 0)
        object.__setattr__(self, "_stopped", False)

    @property
    def threshold(self) -> float:
        return 1.0 / self.alpha

    @property
    def evidence(self) -> float:
        return math.fsum(self._wealth)

    def state(self) -> StopMonitorState:
        ev = self.evidence
        stopped = self._stopped or ev >= self.threshold
        return StopMonitorState(
            n_obs=self._n,
            evidence=ev,
            threshold=self.threshold,
            stopped=stopped,
            alpha=self.alpha,
        )

    def update(self, observation: float) -> StopMonitorState:
        """Incorporate one observation and return the new state."""
        if self._stopped:
            return self.state()
        clipped = clip_observations([observation], self.clip_scale, multiple=self.clip_multiple)[0]
        cap = self.clip_multiple * self.clip_scale
        y = clipped / cap  # in [-1, 1]
        new_wealth = []
        for lam, wealth in zip(self.lambdas, self._wealth, strict=True):
            factor = 1.0 + lam * y
            # Numerical floor: a factor cannot be negative by construction.
            new_wealth.append(wealth * max(factor, 0.0))
        object.__setattr__(self, "_wealth", new_wealth)
        object.__setattr__(self, "_n", self._n + 1)
        ev = self.evidence
        if ev >= self.threshold:
            object.__setattr__(self, "_stopped", True)
        return self.state()

    def update_many(self, observations: Sequence[float]) -> StopMonitorState:
        """Incorporate a batch of observations, stopping at the first crossing."""
        for value in as_floats(observations, name="observations"):
            state = self.update(value)
            if state.stopped:
                return state
        return self.state()


def evaluate_stop_monitor(
    observations: Sequence[float],
    *,
    clip_scale: float,
    alpha: float = 0.05,
    clip_multiple: float = 4.0,
) -> StopMonitorState:
    """Run the stop monitor over a finished series."""
    monitor = StopMonitor(clip_scale=clip_scale, alpha=alpha, clip_multiple=clip_multiple)
    return monitor.update_many(observations)
