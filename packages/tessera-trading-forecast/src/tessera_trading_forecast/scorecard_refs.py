"""The fixed references each target is scored against, by target, horizon and size group.

| Family | No skill | Strong simple baseline |
|---|---|---|
| ``rank``, ``return`` | random ranking | LightGBM |
| ``variance``, ``volatility`` | long-run average | HAR |

The references are fixed here, before any score is seen; a scorecard cannot choose an easier one.
:func:`build_scorecard` reports through :class:`tessera_stats.scoring.ScorecardReferences`, whose
skill is ``1 - score / reference``. That ratio needs a loss that is never negative, so:

* rank scores enter as :func:`rank_loss`, ``1 - IC``, which is 1 for no skill. It measures order
  only and is not a proper score of a distribution; score quantiles and samples with CRPS.
* variances enter as :func:`normalized_qlike`, the QLIKE loss less its value at a perfect
  forecast. Plain QLIKE is negative for small variances, where the ratio would mislead.

Every mean is unweighted over the full sample, and the three producers must be scored on exactly
the same units: a missing unit is refused rather than dropped.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from tessera_stats.scoring import ScorecardReferences, qlike

ALL_SIZES = "all"


@dataclass(frozen=True)
class ReferencePair:
    """Producer names of the two references."""

    no_skill: str
    baseline: str


REFERENCES: dict[str, ReferencePair] = {
    "rank": ReferencePair("random_ranking", "lightgbm"),
    "return": ReferencePair("random_ranking", "lightgbm"),
    "variance": ReferencePair("long_run_average", "har"),
    "volatility": ReferencePair("long_run_average", "har"),
}


def references_for(family: str) -> ReferencePair:
    try:
        return REFERENCES[family]
    except KeyError:
        raise ValueError(f"target family must be one of {sorted(REFERENCES)}") from None


def rank_loss(ic: float) -> float:
    """``1 - IC``: 0 for a perfect order, 1 for no skill, 2 for a reversed order."""
    if not -1.0 <= ic <= 1.0:
        raise ValueError("a rank IC must be in [-1, 1]")
    return 1.0 - ic


def normalized_qlike(realized: float, forecast: float) -> float:
    """``y/h - log(y/h) - 1``: QLIKE less its minimum, 0 when ``h = y``. Needs ``y > 0``."""
    if not realized > 0.0:
        raise ValueError("normalized QLIKE needs a positive realized variance")
    # Rounding can leave a perfect forecast a hair below 0.
    return max(0.0, qlike(realized, forecast) - qlike(realized, realized))


@dataclass(frozen=True)
class ScoredUnit:
    """One producer's loss on one unit: a stock-day, or a day for a rank loss."""

    producer: str
    target: str
    horizon: int
    size_group: str
    unit: str
    loss: float


@dataclass(frozen=True)
class ScorecardEntry:
    """Candidate against the two references for one target, horizon and size group."""

    target: str
    horizon: int
    size_group: str
    units: int
    no_skill_producer: str
    baseline_producer: str
    references: ScorecardReferences

    def as_dict(self) -> dict[str, object]:
        """JSON form. A skill that is undefined (its reference loss is 0) is left out."""
        out: dict[str, object] = {
            "target": self.target,
            "horizon": self.horizon,
            "size_group": self.size_group,
            "units": self.units,
            "no_skill": {"producer": self.no_skill_producer, "loss": self.references.no_skill},
            "baseline": {"producer": self.baseline_producer, "loss": self.references.baseline},
            "candidate_loss": self.references.candidate,
        }
        for name in ("skill_vs_no_skill", "skill_vs_baseline"):
            value = getattr(self.references, name)
            if value is not None:
                out[name] = value
        return out


def build_scorecard(
    scored: Iterable[ScoredUnit], *, candidate: str, families: dict[str, str]
) -> tuple[ScorecardEntry, ...]:
    """One entry per (target, horizon, size group), plus the group ``"all"`` over every unit.

    ``families`` maps each target to a key of :data:`REFERENCES`. Producers other than the
    candidate and the two references are ignored.
    """
    cells: dict[tuple[str, int, str], dict[str, dict[tuple[str, str], float]]] = {}
    for item in scored:
        if item.size_group == ALL_SIZES:
            raise ValueError(f"size group {ALL_SIZES!r} is reserved for the full sample")
        if not math.isfinite(item.loss) or item.loss < 0.0:
            raise ValueError("a loss must be finite and non-negative (see the module docstring)")
        for group in (item.size_group, ALL_SIZES):
            cell = cells.setdefault((item.target, item.horizon, group), {})
            losses = cell.setdefault(item.producer, {})
            key = (item.size_group, item.unit)
            if key in losses:
                raise ValueError(f"{item.producer} scored {item.unit!r} twice")
            losses[key] = item.loss
    entries = []
    for target, horizon, group in sorted(cells):
        if target not in families:
            raise ValueError(f"no target family given for {target!r}")
        pair = references_for(families[target])
        cell = cells[target, horizon, group]
        where = f"{target}/h{horizon}/{group}"
        chosen = {}
        for producer in (pair.no_skill, pair.baseline, candidate):
            if producer not in cell:
                raise ValueError(f"{where}: no scores from {producer!r}")
            chosen[producer] = cell[producer]
        units = set(chosen[candidate])
        for producer, losses in chosen.items():
            if set(losses) != units:
                raise ValueError(f"{where}: {producer!r} was scored on different units")
        means = {name: math.fsum(v.values()) / len(v) for name, v in chosen.items()}
        entries.append(
            ScorecardEntry(
                target=target,
                horizon=horizon,
                size_group=group,
                units=len(units),
                no_skill_producer=pair.no_skill,
                baseline_producer=pair.baseline,
                references=ScorecardReferences(
                    no_skill=means[pair.no_skill],
                    baseline=means[pair.baseline],
                    candidate=means[candidate],
                ),
            )
        )
    return tuple(entries)
