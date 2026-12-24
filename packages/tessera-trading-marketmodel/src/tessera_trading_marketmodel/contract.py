"""What ``workloads/trading-marketmodel`` and this library agree on.

The workload owns the PyTorch model. It gives back plain numbers: one mapping of scores per
horizon, a :class:`~tessera_trading_parity.harness.ForecastPaths` per head, and digests of its
sources and weights. Everything here checks those without importing PyTorch.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from tessera_trading_forecast.records import ForecastFile, rank_score_rows
from tessera_trading_panel import Panel
from tessera_trading_parity import code_path_digest
from tessera_trading_parity.harness import (
    ForecastPaths,
    max_abs_difference,
    missing_pairs,
    run_paths,
)

from ._common import MarketModelRefused, finite, parse_utc, peer_refusals, utc_text
from .admission import admit_panel
from .spec import HORIZONS

PRODUCER = "market_model"
TARGET = "residual_return"
Scores = Mapping[str, float]


def source_digest(*workload_sources: str | Path) -> str:
    """The parity package's digest of the code it runs, over this library and the workload files
    that produce a forecast."""
    library = sorted(Path(__file__).resolve().parent.glob("*.py"))
    with peer_refusals():
        return code_path_digest(*library, *workload_sources)


def check_heads(heads: Mapping[int, Scores]) -> dict[int, dict[str, float]]:
    """One session's output: exactly one direct head per horizon, over the same stocks."""
    if not isinstance(heads, Mapping) or set(heads) != set(HORIZONS):
        raise MarketModelRefused(
            "horizon_unsupported", f"needs one direct head for each of {list(HORIZONS)}"
        )
    if len({frozenset(scores) for scores in heads.values()}) != 1:
        raise MarketModelRefused("heads_misaligned", "the heads scored different stocks")
    with peer_refusals():
        return {
            horizon: {
                name: finite(heads[horizon][name], f"{name} at horizon {horizon}")
                for name in sorted(heads[horizon])
            }
            for horizon in HORIZONS
        }


def synthetic_forecast_file(as_of: str, heads: Mapping[int, Scores]) -> ForecastFile:
    """One session's scores for both horizons as a forecast file, always labelled synthetic."""
    checked = check_heads(heads)
    with peer_refusals():
        moment = utc_text(parse_utc(as_of, "as_of"))
        rows = [
            row
            for horizon, scores in checked.items()
            for row in rank_score_rows(moment, TARGET, horizon, scores)
        ]
        return ForecastFile(PRODUCER, moment, tuple(rows), synthetic=True)


@dataclass(frozen=True)
class PathCheck:
    """How one run's two forecast paths compare. This is not a parity pass: it has no flips, no
    perturbations and no rerun, and it is not logged."""

    forecasts: int
    missing_pairs: int
    max_abs_difference: float

    def within(self, tolerance: float) -> bool:
        return not self.missing_pairs and self.max_abs_difference <= tolerance


def check_paths(
    model: ForecastPaths, panel: Panel, sessions: Iterable[str] | None = None
) -> PathCheck:
    """Run both paths once on a synthetic panel: a quick look before the full parity check."""
    admit_panel(panel, purpose="evaluation")
    with peer_refusals():
        outputs = run_paths(model, panel, sessions)
        difference = max_abs_difference(outputs.train, outputs.serve)
    missing = len(missing_pairs(outputs.train, outputs.serve))
    return PathCheck(sum(map(len, outputs.train.values())), missing, difference)
