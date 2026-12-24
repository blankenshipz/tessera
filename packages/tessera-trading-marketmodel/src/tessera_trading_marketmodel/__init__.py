"""Specification, input alignment and data gate of the synthetic-only market model.

A pure library, without PyTorch: the model itself is in ``workloads/trading-marketmodel``. ``spec``
fixes the shape and the exact parameter count, ``alignment`` puts panel tokens and labels on one
grid, ``admission`` decides which panels may be read, and ``contract`` and ``manifest`` are what the
workload hands back. Real data is refused, and nothing here places an order.
"""

from __future__ import annotations

from ._common import MarketModelRefused
from .admission import (
    Admission,
    ParityEvidence,
    admit_panel,
    check_admission,
    is_synthetic,
    model_code_digest,
    recorded_flips,
    require_head_parity,
    require_zero_flip_parity,
)
from .alignment import (
    TargetBatch,
    TokenBatch,
    align_day,
    align_targets,
    align_tokens,
    check_batch,
    check_sessions,
    day_batch,
    token_batch,
    training_batch,
)
from .contract import (
    PathCheck,
    check_heads,
    check_paths,
    source_digest,
    synthetic_forecast_file,
)
from .manifest import RunManifest, manifest_digest
from .spec import HORIZONS, MarketModelSpec, spec_digest

__all__ = [
    "HORIZONS",
    "Admission",
    "MarketModelRefused",
    "MarketModelSpec",
    "ParityEvidence",
    "PathCheck",
    "RunManifest",
    "TargetBatch",
    "TokenBatch",
    "admit_panel",
    "align_day",
    "align_targets",
    "align_tokens",
    "check_admission",
    "check_batch",
    "check_heads",
    "check_paths",
    "check_sessions",
    "day_batch",
    "is_synthetic",
    "manifest_digest",
    "model_code_digest",
    "recorded_flips",
    "require_head_parity",
    "require_zero_flip_parity",
    "source_digest",
    "spec_digest",
    "synthetic_forecast_file",
    "token_batch",
    "training_batch",
]
