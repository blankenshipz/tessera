"""Scoring vocabulary for the Research-base harness (ADR 0341).

The cost, the kill threshold, the evidence class and the annualisation of a gate score are not
defaults here: they are the ``scoring`` terms of the instance's locked plan, and the core score
route refuses any other value. So are the cost contract, stress, capacity, deflated-Sharpe bar,
trial floor, concentration rule and criteria. This module re-exports the generic pieces a Trading
caller needs and builds the evidence those terms read. It ships no model, no real experiment and
no vendor wiring.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from tessera_control.score_terms import (
    DECLARATION_VERSION,
    TRIAL_COUNT,
    declaration_bytes,
    declaration_digest,
    evidence_series_names,
    periods_bytes,
    periods_digest,
    series_bytes,
    series_digest,
)
from tessera_control.scoring_harness import (
    PARTICIPATION_SERIES,
    CostModel,
    kill_nonpositive_net_sharpe,
)


def traded_legs(
    previous: Mapping[str, float] | None, current: Mapping[str, float]
) -> tuple[float, float]:
    """``(buys, sells)``: the weight bought and sold to move from one book to the next, both
    non-negative. These are a period's values of the ``scoring.cost.legs`` series; a half-sum
    turnover is half their sum. A name absent from a book weighs zero and ``previous=None`` is
    an empty book, as in ``turnover_between``; pass the drifted book when the plan's
    ``turnover_basis`` is ``drifted_pre_trade``. For one bucket's legs, pass its names only."""
    before = {} if previous is None else previous
    changes = [
        current.get(name, 0.0) - before.get(name, 0.0) for name in sorted({*before, *current})
    ]
    if not all(math.isfinite(change) for change in changes):
        raise ValueError("every weight must be finite")
    return (
        math.fsum(change for change in changes if change > 0),
        math.fsum(-change for change in changes if change < 0),
    )


def trial_count_declaration(
    *, name: str, rule_id: str, stage_key: str, configurations: Sequence[Any]
) -> dict[str, Any]:
    """The ``trial_count`` declaration of a stage that tried ``configurations`` (JSON values,
    in any order; a repeated one is counted once). Stages that ran one sweep over several folds
    pass the same list, so they name the same digest and the sweep raises *N* once."""
    tried = sorted(
        {json.dumps(item, sort_keys=True, separators=(",", ":")) for item in configurations}
    )
    if not tried:
        raise ValueError("a trial count needs at least one configuration")
    listed = "[" + ",".join(tried) + "]"
    return {
        "version": DECLARATION_VERSION,
        "kind": TRIAL_COUNT,
        "name": name,
        "rule_id": rule_id,
        "stage_key": stage_key,
        "configurations_tried": len(tried),
        "configurations_digest": hashlib.sha256(listed.encode("utf-8")).hexdigest(),
    }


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
    """Write a stage's declaration (a row exclusion or a trial count) as exactly the bytes a gate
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
    "PARTICIPATION_SERIES",
    "CostModel",
    "declaration_bytes",
    "declaration_digest",
    "evidence_series_names",
    "kill_nonpositive_net_sharpe",
    "periods_bytes",
    "periods_digest",
    "series_bytes",
    "series_digest",
    "traded_legs",
    "trial_count_declaration",
    "write_declaration_output",
    "write_periods_output",
    "write_series_output",
]
