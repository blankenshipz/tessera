"""Stress for the Tessera Trading policy engine: reshuffled history, named crises, injected faults.

It checks that a guard and a kill switch fire on bad input, and which settings the results hang on.
The engine is reached through callables only. Every output is labelled ``synthetic`` or
``resampled``, and none is a gate verdict. Standard library only; no network.
"""

from ._common import HOLDOUT_START, StressRefused
from .blocks import DEFAULT_BLOCK_SESSIONS, Resample, resample_blocks
from .faults import (
    Fault,
    InjectedFault,
    MissingPrices,
    RunawayTrading,
    StaleData,
    fault_from_mapping,
)
from .fragility import BreakRule, FragilityReport, check_fragility
from .record import (
    RECORD_FORMAT,
    RESAMPLED,
    SYNTHETIC,
    canonical_bytes,
    digest,
    make_record,
    verify_record,
)
from .runner import (
    Engine,
    GuardVerdict,
    Observation,
    StressContext,
    StressResult,
    run_fault,
    run_scenario,
    run_tape,
)
from .scenarios import (
    Scenario,
    ScenarioLibrary,
    ScoredDay,
    SurpriseSelection,
    dated_scenario,
    default_scenarios,
    flash_crash,
    library_digest,
    load_library,
    parse_library,
    pin_library,
    select_surprise_days,
    slice_tape,
    surprise_scenario,
    verify_selection,
)
from .tape import (
    Tape,
    TapeRow,
    make_tape,
    prices_from_returns,
    returns_from_prices,
    tape_from_mapping,
)

__all__ = [
    "BreakRule",
    "DEFAULT_BLOCK_SESSIONS",
    "Engine",
    "Fault",
    "FragilityReport",
    "GuardVerdict",
    "HOLDOUT_START",
    "InjectedFault",
    "MissingPrices",
    "Observation",
    "RECORD_FORMAT",
    "RESAMPLED",
    "Resample",
    "RunawayTrading",
    "SYNTHETIC",
    "Scenario",
    "ScenarioLibrary",
    "ScoredDay",
    "StaleData",
    "StressContext",
    "StressRefused",
    "StressResult",
    "SurpriseSelection",
    "Tape",
    "TapeRow",
    "canonical_bytes",
    "check_fragility",
    "dated_scenario",
    "default_scenarios",
    "digest",
    "fault_from_mapping",
    "flash_crash",
    "library_digest",
    "load_library",
    "make_record",
    "make_tape",
    "parse_library",
    "pin_library",
    "prices_from_returns",
    "resample_blocks",
    "returns_from_prices",
    "run_fault",
    "run_scenario",
    "run_tape",
    "select_surprise_days",
    "slice_tape",
    "surprise_scenario",
    "tape_from_mapping",
    "verify_record",
    "verify_selection",
]
