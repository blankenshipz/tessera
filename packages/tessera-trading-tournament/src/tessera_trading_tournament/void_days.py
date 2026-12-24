"""Voiding a day for every contestant, on data checks alone and before any score exists.

:func:`decide_void_day` takes data checks and nothing else, so no forecast or score can sway it.
The ledger refuses a void after the day is scored, and a score after the day is voided.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_tournament.records import (
    TournamentRefused,
    check_day,
    check_text,
    labelled,
)
from tessera_trading_tournament.season_ledger import SeasonLedger


@dataclass(frozen=True)
class DataCheck:
    """One check of the day's shared input data."""

    name: str
    passed: bool
    affects_all: bool  # whether a failure reaches every contestant's inputs or outcomes
    detail: str

    def __post_init__(self) -> None:
        check_text(self.name, "check name")
        check_text(self.detail, "check detail")
        if not isinstance(self.passed, bool) or not isinstance(self.affects_all, bool):
            raise TournamentRefused("invalid_field", "passed and affects_all are true or false")


def decide_void_day(trading_date: str, checks: Sequence[DataCheck]) -> dict[str, Any]:
    """Void when any failed check affects every contestant. One contestant's own data problem
    is that contestant's missed or thin entry, not a void day."""
    check_day(trading_date)
    if not checks or not all(isinstance(check, DataCheck) for check in checks):
        raise TournamentRefused("data_checks_missing", "a void decision needs data checks")
    return labelled(
        {
            "trading_date": trading_date,
            "void": any(not check.passed and check.affects_all for check in checks),
            "checks": [asdict(check) for check in checks],
        }
    )


def record_void_day(
    ledger: SeasonLedger, trading_date: str, checks: Sequence[DataCheck]
) -> dict[str, Any]:
    """Decide, and record the day as void. Refuses when the checks do not void it."""
    decision = decide_void_day(trading_date, checks)
    if not decision["void"]:
        raise TournamentRefused("day_not_void", "no failed data check affects every contestant")
    return ledger.add_void_day(trading_date, decision["checks"])
