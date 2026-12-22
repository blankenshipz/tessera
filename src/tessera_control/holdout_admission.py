"""Admission exemption for a plan-sealed holdout stage: the seam, with no exemption yet.

``availability.check_spec_availability`` asks before the ordinary rules run. An exemption lifts
two refusals for that spec only, ``as_of_after_sealed_window_start`` and
``input_after_plan_test_start``; every other check still runs.
"""

from __future__ import annotations

import sqlite3
from typing import Any


def exemption_applies(connection: sqlite3.Connection, spec: Any) -> bool:
    """Whether ``spec`` is the one planned holdout opening. Not implemented: never."""
    return False


__all__ = ["exemption_applies"]
