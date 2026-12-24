"""Multi-period policy engine for the Tessera Trading platform.

Direct-horizon forecasts, a trailing risk estimate, uncertainty and trading cost go in; one
long-only plan a period comes out, as the book's own ``ApprovedPlan``. It plans on paper only: there
is no live mode, no broker client and no network code. Its own code uses the standard library,
``tessera_trading`` and ``tessera_trading_book``.
"""

from ._canon import CannotPlan, PolicyError
from .bands import apply_name_bands, band_widths
from .inputs import (
    DecisionInputs,
    InputRow,
    ReturnHistory,
    ScoredOutcome,
    inputs_from_forecast_file,
)
from .objective import ObjectiveValue, Problem, SectorCap, evaluate
from .optimizer import SolverResult, solve
from .planner import PolicyDecision, PolicyPlanner, SolverSummary, effective_limits
from .returns_map import ReturnMap, centred_ranks, map_returns
from .risk_model import RiskModel, check_covariance, estimate_risk
from .runner import (
    BookSummary,
    Comparison,
    DecisionRecord,
    PolicyRun,
    compare_books,
    run_policy,
    verify_decisions,
)
from .scenarios import Rollout, ScenarioSet, draw_scenarios, rollout
from .schedule import ExecutionSchedule, TradeSchedule, build_schedule
from .spec import LIVE_EXECUTION, MODES, PolicySpec, load_policy_spec
from .synthetic import benchmark_limits, benchmark_spec, synthetic_tape

__all__ = [
    "LIVE_EXECUTION",
    "MODES",
    "BookSummary",
    "CannotPlan",
    "Comparison",
    "DecisionInputs",
    "DecisionRecord",
    "ExecutionSchedule",
    "InputRow",
    "ObjectiveValue",
    "PolicyDecision",
    "PolicyError",
    "PolicyPlanner",
    "PolicyRun",
    "PolicySpec",
    "Problem",
    "ReturnHistory",
    "ReturnMap",
    "RiskModel",
    "Rollout",
    "ScenarioSet",
    "ScoredOutcome",
    "SectorCap",
    "SolverResult",
    "SolverSummary",
    "TradeSchedule",
    "apply_name_bands",
    "band_widths",
    "benchmark_limits",
    "benchmark_spec",
    "build_schedule",
    "centred_ranks",
    "check_covariance",
    "compare_books",
    "draw_scenarios",
    "effective_limits",
    "estimate_risk",
    "evaluate",
    "inputs_from_forecast_file",
    "load_policy_spec",
    "map_returns",
    "rollout",
    "run_policy",
    "solve",
    "synthetic_tape",
    "verify_decisions",
]
