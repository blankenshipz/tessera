"""Simulated paper and shadow-live execution for the Tessera Trading platform.

Order lifecycle, a fill simulator, pre-trade risk checks with a kill switch, and a cash and
position ledger whose identities can be checked. It sends no order anywhere: a live mode is
refused and there is no network code or broker interface here.
"""

from ._common import ExecutionRefused, Rejection
from .broker import KillSwitchEvent, PaperBroker, PendingCancel, Verification, run_events
from .ledger import (
    ClosedLot,
    InvariantCheck,
    Lot,
    PendingSettlement,
    PortfolioLedger,
    ReconciliationSummary,
    check_invariants,
)
from .modes import ExecutionMode, LiveGate, require_simulated_mode
from .orders import (
    TRANSITIONS,
    ExecutionReport,
    FillEvent,
    IdempotencyConflict,
    InvalidTransition,
    OrderIntent,
    OrderManager,
    OrderRecord,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
    report_problems,
)
from .risk import (
    RISK_CODES,
    KillSwitch,
    RiskContext,
    RiskDecision,
    RiskLimits,
    evaluate_order,
)
from .simulator import (
    BarUsage,
    BorrowPolicy,
    MarketBar,
    Session,
    SessionCalendar,
    SimulatedFill,
    SimulatorConfig,
    SymbolProfile,
    simulate_fill,
)

__all__ = [
    "RISK_CODES",
    "TRANSITIONS",
    "BarUsage",
    "BorrowPolicy",
    "ClosedLot",
    "ExecutionMode",
    "ExecutionRefused",
    "ExecutionReport",
    "FillEvent",
    "IdempotencyConflict",
    "InvalidTransition",
    "InvariantCheck",
    "KillSwitch",
    "KillSwitchEvent",
    "LiveGate",
    "Lot",
    "MarketBar",
    "OrderIntent",
    "OrderManager",
    "OrderRecord",
    "OrderStatus",
    "OrderType",
    "PaperBroker",
    "PendingCancel",
    "PendingSettlement",
    "PortfolioLedger",
    "ReconciliationSummary",
    "Rejection",
    "RiskContext",
    "RiskDecision",
    "RiskLimits",
    "Session",
    "SessionCalendar",
    "Side",
    "SimulatedFill",
    "SimulatorConfig",
    "SymbolProfile",
    "TimeInForce",
    "Verification",
    "check_invariants",
    "evaluate_order",
    "report_problems",
    "require_simulated_mode",
    "run_events",
    "simulate_fill",
]
