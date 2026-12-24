"""As-of snapshots and the checks on them, for the Tessera Trading module.

A pure library, standard library only at import. ``freeze`` records what was known at the cut and
how old it was, ``delays`` rebuilds that in a backtest, ``nudge`` moves the inputs within their
normal revisions, ``attribution`` splits a forecast change, ``gap`` compares the predicted with the
realized return and ``margins`` proposes a planning margin. Nothing here decides or applies
anything.
"""

from __future__ import annotations

from ._common import (
    EVIDENCE_CLASSES,
    MIXED_EVIDENCE,
    SnapshotRefused,
    canonical_bytes,
    digest,
    seal,
)
from ._forecast import linear_forecast
from .attribution import ORDER, attribute_change
from .delays import build_schedule, check_schedule, rebuild, record_period, replay
from .freeze import compare, freeze, model_inputs, verify
from .gap import exploitation_gap
from .margins import propose_margin
from .nudge import nudge_test, revision_ranges

__all__ = [
    "EVIDENCE_CLASSES",
    "MIXED_EVIDENCE",
    "ORDER",
    "SnapshotRefused",
    "attribute_change",
    "build_schedule",
    "canonical_bytes",
    "check_schedule",
    "compare",
    "digest",
    "exploitation_gap",
    "freeze",
    "linear_forecast",
    "model_inputs",
    "nudge_test",
    "propose_margin",
    "rebuild",
    "record_period",
    "replay",
    "revision_ranges",
    "seal",
    "verify",
]
