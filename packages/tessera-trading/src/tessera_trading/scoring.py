"""Scoring vocabulary for the Research-base harness (ADR 0201).

The cost, the kill threshold, the evidence class and the annualisation of a gate score are not
defaults here: they are the ``scoring`` terms of the instance's locked plan, and the core score
route refuses any other value. This module re-exports the generic pieces a Trading caller needs.
It ships no model, no real experiment and no vendor wiring.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from tessera_control.score_terms import periods_bytes, periods_digest
from tessera_control.scoring_harness import CostModel, kill_nonpositive_net_sharpe


def write_periods_output(rows: list[Mapping[str, Any]], path_or_fp: str | Path | IO[bytes]) -> str:
    """Write a stage's returns output as exactly the bytes a gate score binds to
    (``periods_bytes``: floats normalised, so an integer ``turnover`` of ``0`` is ``0.0``) and
    return their sha256, which equals ``periods_digest`` of the rows the score API parses.
    ``path_or_fp`` is a path or a binary file object."""
    data = periods_bytes(rows)
    if isinstance(path_or_fp, str | Path):
        Path(path_or_fp).write_bytes(data)
    else:
        path_or_fp.write(data)
    return periods_digest(rows)


__all__ = [
    "CostModel",
    "kill_nonpositive_net_sharpe",
    "periods_bytes",
    "periods_digest",
    "write_periods_output",
]
