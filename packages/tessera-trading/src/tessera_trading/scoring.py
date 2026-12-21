"""Scoring vocabulary for the Research-base harness (ADR 0341).

The cost, the kill threshold, the evidence class and the annualisation of a gate score are not
defaults here: they are the ``scoring`` terms of the instance's locked plan, and the core score
route refuses any other value. This module re-exports the generic pieces a Trading caller needs.
It ships no model, no real experiment and no vendor wiring.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from tessera_control.score_terms import (
    declaration_bytes,
    declaration_digest,
    periods_bytes,
    periods_digest,
    series_bytes,
    series_digest,
)
from tessera_control.scoring_harness import CostModel, kill_nonpositive_net_sharpe


def write_periods_output(rows: list[Mapping[str, Any]], path_or_fp: str | Path | IO[bytes]) -> str:
    """Write a stage's returns output as exactly the bytes a gate score binds to
    (``periods_bytes``: floats normalised, so an integer ``turnover`` of ``0`` is ``0.0``) and
    return their sha256, which equals ``periods_digest`` of the rows the score API parses.
    ``path_or_fp`` is a path or a binary file object."""
    _write(periods_bytes(rows), path_or_fp)
    return periods_digest(rows)


def write_series_output(
    name: str, rows: list[Mapping[str, Any]], path_or_fp: str | Path | IO[bytes]
) -> str:
    """Write a stage's named per-period evidence series as exactly the bytes a gate score binds
    to (``series_bytes``) and return their sha256, which equals ``series_digest``."""
    _write(series_bytes(name, rows), path_or_fp)
    return series_digest(name, rows)


def write_declaration_output(
    declaration: Mapping[str, Any], path_or_fp: str | Path | IO[bytes]
) -> str:
    """Write a stage's declaration (for example a row exclusion) as exactly the bytes a gate
    score binds to (``declaration_bytes``) and return their sha256, which equals
    ``declaration_digest``. A malformed declaration raises ``ValueError`` before anything is
    written."""
    _write(declaration_bytes(declaration), path_or_fp)
    return declaration_digest(declaration)


def _write(data: bytes, path_or_fp: str | Path | IO[bytes]) -> None:
    if isinstance(path_or_fp, str | Path):
        Path(path_or_fp).write_bytes(data)
    else:
        path_or_fp.write(data)


__all__ = [
    "CostModel",
    "declaration_bytes",
    "declaration_digest",
    "kill_nonpositive_net_sharpe",
    "periods_bytes",
    "periods_digest",
    "series_bytes",
    "series_digest",
    "write_declaration_output",
    "write_periods_output",
    "write_series_output",
]
