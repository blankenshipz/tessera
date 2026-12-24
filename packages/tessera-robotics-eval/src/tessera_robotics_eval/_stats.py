"""Small-sample statistics from the standard library only."""

from __future__ import annotations

import math
from collections.abc import Sequence
from statistics import NormalDist


def require_open_unit(value: float, name: str) -> None:
    if not 0 < value < 1:
        raise ValueError(f"{name} must be between 0 and 1, exclusive")


def percentile(values: Sequence[float], fraction: float) -> float:
    """Percentile with linear interpolation between the two nearest ranks."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _central_probability(theta: float, df: int) -> float:
    """P(|T| <= sqrt(df) * tan(theta)), the finite series for an integer ``df``."""
    odd = df % 2 == 1
    cos_squared = math.cos(theta) ** 2
    term = math.cos(theta) if odd else 1.0
    total = 0.0 if df == 1 else term
    for k in range(3 if odd else 2, df - 1, 2):
        term *= (k - 1) / k * cos_squared
        total += term
    if odd:
        return 2 / math.pi * (theta + math.sin(theta) * total)
    return math.sin(theta) * total


def student_t_critical(confidence_level: float, df: int) -> float:
    """Two-sided critical value of Student's t."""
    require_open_unit(confidence_level, "confidence_level")
    if df < 1:
        raise ValueError("df must be at least 1")
    if df > 200:  # The asymptotic expansion around the normal quantile is accurate here.
        z = NormalDist().inv_cdf((1 + confidence_level) / 2)
        first = (z**3 + z) / (4 * df)
        return z + first + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
    low, high = 0.0, math.pi / 2
    for _ in range(100):
        middle = (low + high) / 2
        if _central_probability(middle, df) < confidence_level:
            low = middle
        else:
            high = middle
    return math.sqrt(df) * math.tan(low)
