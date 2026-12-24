"""Domain-neutral research statistics for Tessera.

The package is stdlib-only: sequential tests, stop monitors, rollback
detectors, proper scores, PIT and calibration diagnostics,
selection-bias corrections for Sharpe ratios, success-rate intervals, and
constrained Pareto ranking. It has no campaign, ledger or module wiring,
and it ships no strategy values or empirical results.

See ``docs/research-stats.md`` for a short guide and the module docstrings
for formulas and citations.
"""

from tessera_stats.bands import (
    ConfidenceBandPoint,
    always_valid_mean_band,
    band_at,
    normal_mixture_halfwidth,
)
from tessera_stats.binomial import (
    BinomialInterval,
    ClusterBootstrapInterval,
    ClusteredWilsonInterval,
    PairedDifferenceInterval,
    clopper_pearson_interval,
    cluster_bootstrap_interval,
    cluster_counts,
    clustered_wilson_interval,
    paired_success_difference,
    wilson_interval,
)
from tessera_stats.calibration import (
    IntervalCoverage,
    QuantileCoverage,
    ReliabilityDiagram,
    interval_coverage,
    quantile_coverage,
    reliability_diagram,
)
from tessera_stats.cusum import (
    CusumCalibration,
    CusumDetector,
    CusumState,
    calibrate_cusum_threshold,
    season_max_statistic,
)
from tessera_stats.diebold_mariano import DieboldMarianoResult, diebold_mariano
from tessera_stats.eprocess import StopMonitor, StopMonitorState, evaluate_stop_monitor
from tessera_stats.error_budget import (
    ErrorBudget,
    allocate_slices,
    bonferroni_alpha,
    front_loaded_weights,
    sidak_alpha,
)
from tessera_stats.pareto import (
    ConstraintSpec,
    HypervolumeResult,
    ParetoRanking,
    RankedCandidate,
    constraint_violations,
    crowding_distances,
    dominates,
    hypervolume,
    non_dominated_sort,
    rank_candidates,
)
from tessera_stats.pit import (
    PitHistogram,
    pit_from_ensemble,
    pit_gaussian,
    pit_histogram,
    tail_surprise,
)
from tessera_stats.scoring import (
    ScorecardReferences,
    crps_ensemble,
    crps_from_quantiles,
    crps_gaussian,
    energy_score,
    mean_qlike,
    qlike,
    twcrps_ensemble,
    weighted_interval_score,
)
from tessera_stats.sequential import (
    GroupSequentialDesign,
    PlannedTestResult,
    evaluate_planned_test,
    group_sequential_design,
    minimum_detectable_effect,
    power,
)
from tessera_stats.sharpe import (
    DeflatedSharpeResult,
    ProbabilisticSharpeResult,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    probabilistic_sharpe_ratio,
)

__all__ = [
    "BinomialInterval",
    "ClusterBootstrapInterval",
    "ClusteredWilsonInterval",
    "ConfidenceBandPoint",
    "ConstraintSpec",
    "CusumCalibration",
    "CusumDetector",
    "CusumState",
    "DeflatedSharpeResult",
    "DieboldMarianoResult",
    "ErrorBudget",
    "GroupSequentialDesign",
    "HypervolumeResult",
    "IntervalCoverage",
    "PairedDifferenceInterval",
    "ParetoRanking",
    "PitHistogram",
    "PlannedTestResult",
    "ProbabilisticSharpeResult",
    "QuantileCoverage",
    "RankedCandidate",
    "ReliabilityDiagram",
    "ScorecardReferences",
    "StopMonitor",
    "StopMonitorState",
    "allocate_slices",
    "always_valid_mean_band",
    "band_at",
    "bonferroni_alpha",
    "calibrate_cusum_threshold",
    "clopper_pearson_interval",
    "cluster_bootstrap_interval",
    "cluster_counts",
    "clustered_wilson_interval",
    "constraint_violations",
    "crowding_distances",
    "crps_ensemble",
    "crps_from_quantiles",
    "crps_gaussian",
    "deflated_sharpe_ratio",
    "diebold_mariano",
    "dominates",
    "energy_score",
    "evaluate_planned_test",
    "evaluate_stop_monitor",
    "expected_max_sharpe",
    "front_loaded_weights",
    "group_sequential_design",
    "hypervolume",
    "interval_coverage",
    "mean_qlike",
    "minimum_detectable_effect",
    "non_dominated_sort",
    "normal_mixture_halfwidth",
    "paired_success_difference",
    "pit_from_ensemble",
    "pit_gaussian",
    "pit_histogram",
    "power",
    "probabilistic_sharpe_ratio",
    "qlike",
    "quantile_coverage",
    "rank_candidates",
    "reliability_diagram",
    "season_max_statistic",
    "sidak_alpha",
    "tail_surprise",
    "twcrps_ensemble",
    "weighted_interval_score",
    "wilson_interval",
]
