"""Timing diagnostics and the persistence-aware objective (Tessera Trading), synthetic only.

* ``prereg``: the digest-pinned pre-registration both studies need, with no defaults;
* ``timing_ic``, ``timing_book``, ``timing_validation``: the timing scorecard (R3);
* ``persistence``, ``smoothing_control``: the objective, its controls and the cut rules (R4);
* ``fitters``: what fits an objective: the ridge, or a LightGBM trainer on synthetic data only;
* ``cli``: ``tessera trading diagnostics prereg|timing|persistence``.

This level exports the pre-registration and the fitters. Import a study from its own module.

A diagnostic is never a gate number: nothing here changes a verdict or selects a horizon.
"""

from .fitters import FittedModel, Fitter, LightGBMFitter, RidgeFitter
from .prereg import (
    EVIDENCE,
    PREREG_FORMAT,
    Cell,
    ChangePenalty,
    DiagnosticsRefused,
    Prereg,
    Proxy,
    canonical_bytes,
    load_pinned,
    load_prereg,
    parse_json,
    parse_prereg,
    prereg_digest,
    require_digest,
    write_pinned,
)

__all__ = [
    "EVIDENCE",
    "PREREG_FORMAT",
    "Cell",
    "ChangePenalty",
    "DiagnosticsRefused",
    "FittedModel",
    "Fitter",
    "LightGBMFitter",
    "Prereg",
    "Proxy",
    "RidgeFitter",
    "canonical_bytes",
    "load_pinned",
    "load_prereg",
    "parse_json",
    "parse_prereg",
    "prereg_digest",
    "require_digest",
    "write_pinned",
]
