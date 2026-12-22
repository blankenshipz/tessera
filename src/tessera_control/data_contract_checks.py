"""Admission checks of a plan's ``data_contract``: the seam, with no check yet.

``availability.check_spec_availability`` calls this last. A declared contract is readable as
``research_split_checks.declared_split_policy(...)["data_contract"]`` but is not enforced yet,
so ``plan_enforcement`` refuses a plan that declares one before this seam is reached.
"""

from __future__ import annotations

import sqlite3
from typing import Any


def check_spec(connection: sqlite3.Connection, spec: Any) -> None:
    """Refuse (``AvailabilityRefused``) a cut that breaks the contract. Not implemented: no-op."""


__all__ = ["check_spec"]
