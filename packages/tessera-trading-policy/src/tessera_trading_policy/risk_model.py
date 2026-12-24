"""A one-factor covariance from trailing returns: ``beta beta' f + diag(s)``.

The factor is the equal-weighted return of the names present each session. Beta is shrunk towards 1
and specific variance towards the cross-sectional average. Only the caller's history is read, and
:mod:`.inputs` has already refused any return known after the cutoff.

With a factor variance of at least 0 and every specific variance above 0 the matrix is symmetric
positive definite by construction. ``RiskModel`` checks those conditions; ``check_covariance`` tests
a written-out matrix.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ._canon import CannotPlan, FrozenDict, PolicyError
from .inputs import ReturnHistory
from .spec import PolicySpec

RISK_INVALID = "risk_model_invalid"
#: Smallest specific variance: a daily volatility of 1 bp, for a price that has not moved.
VARIANCE_FLOOR = 1e-8


@dataclass(frozen=True)
class RiskModel:
    """Per session. ``unmodelled`` names had too few returns and have no risk estimate."""

    beta: FrozenDict
    factor_variance: float
    specific_variance: FrozenDict
    sessions: int
    unmodelled: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if set(self.beta) != set(self.specific_variance):
            raise PolicyError(RISK_INVALID, "beta and specific variance cover different names")
        if not all(math.isfinite(v) for v in (*self.beta.values(), self.factor_variance)):
            raise PolicyError(RISK_INVALID, "the risk model is not finite")
        if self.factor_variance < 0.0 or not all(
            0.0 < v < math.inf for v in self.specific_variance.values()
        ):
            raise PolicyError(RISK_INVALID, "the covariance is not positive definite")

    def covariance(self, names: Sequence[str]) -> list[list[float]]:
        return [
            [
                self.beta[a] * self.beta[b] * self.factor_variance
                + (self.specific_variance[a] if a == b else 0.0)
                for b in names
            ]
            for a in names
        ]

    def variance(self, weights: Mapping[str, float]) -> float:
        """The variance of the modelled part of ``weights``."""
        held = {s: w for s, w in weights.items() if s in self.beta}
        exposure = math.fsum(w * self.beta[s] for s, w in held.items())
        return exposure**2 * self.factor_variance + math.fsum(
            w * w * self.specific_variance[s] for s, w in held.items()
        )


def check_covariance(matrix: Sequence[Sequence[float]], *, tolerance: float = 1e-12) -> None:
    """Refuse a matrix that is not finite, square, symmetric and positive semidefinite.
    ``tolerance`` is relative to the largest diagonal entry."""
    n = len(matrix)
    if any(len(row) != n for row in matrix):
        raise PolicyError(RISK_INVALID, "the covariance is not square")
    if not all(math.isfinite(v) for row in matrix for v in row):
        raise PolicyError(RISK_INVALID, "the covariance is not finite")
    slack = tolerance * max((abs(matrix[i][i]) for i in range(n)), default=0.0)
    if any(abs(matrix[i][j] - matrix[j][i]) > slack for i in range(n) for j in range(i)):
        raise PolicyError(RISK_INVALID, "the covariance is not symmetric")
    # Symmetric elimination: every pivot, and what is left when a pivot is 0, must not be negative.
    work = [list(row) for row in matrix]
    for k in range(n):
        pivot = work[k][k]
        if pivot < -slack:
            raise PolicyError(RISK_INVALID, "the covariance is not positive semidefinite")
        if pivot <= slack:
            if any(abs(work[i][k]) > math.sqrt(slack) * 1e-3 + slack for i in range(k + 1, n)):
                raise PolicyError(RISK_INVALID, "the covariance is not positive semidefinite")
            continue
        for i in range(k + 1, n):
            factor = work[i][k] / pivot
            for j in range(k + 1, n):
                work[i][j] -= factor * work[k][j]


def estimate_risk(history: ReturnHistory, names: Iterable[str], spec: PolicySpec) -> RiskModel:
    """The model for ``names``, from the last ``risk_lookback`` sessions of ``history``."""
    first = max(0, len(history.known_at) - spec.risk_lookback)
    window = {name: history.returns[name][first:] for name in history.returns}
    sessions = len(history.known_at) - first
    factor: list[float | None] = []
    for j in range(sessions):
        present = [series[j] for series in window.values() if series[j] is not None]
        factor.append(math.fsum(present) / len(present) if present else None)

    beta, specific, unmodelled = {}, {}, []
    for name in sorted(set(names)):
        pairs = [
            (r, f) for r, f in zip(window.get(name, ()), factor, strict=False) if r is not None
        ]
        count = len(pairs)
        if count < spec.risk_min_history:
            unmodelled.append(name)
            continue
        mean_r = math.fsum(r for r, _ in pairs) / count
        mean_f = math.fsum(f for _, f in pairs) / count
        spread = math.fsum((f - mean_f) ** 2 for _, f in pairs)
        raw = 1.0
        if spread > 0.0:
            raw = math.fsum((r - mean_r) * (f - mean_f) for r, f in pairs) / spread
        beta[name] = (1.0 - spec.risk_shrinkage) * raw + spec.risk_shrinkage
        left = math.fsum((r - mean_r - raw * (f - mean_f)) ** 2 for r, f in pairs)
        specific[name] = left / (count - 2)
    if not beta:
        raise CannotPlan("risk_history_insufficient")
    average = math.fsum(specific.values()) / len(specific)
    known = [f for f in factor if f is not None]
    mean = math.fsum(known) / len(known)
    keep = 1.0 - spec.risk_shrinkage
    return RiskModel(
        beta=FrozenDict(beta),
        factor_variance=math.fsum((f - mean) ** 2 for f in known) / (len(known) - 1),
        specific_variance=FrozenDict(
            {
                name: max(VARIANCE_FLOOR, keep * v + spec.risk_shrinkage * average)
                for name, v in specific.items()
            }
        ),
        sessions=sessions,
        unmodelled=tuple(unmodelled),
    )
