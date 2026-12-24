"""Planted-shift benchmark for the Trading platform's adaptation contestants.

A synthetic elimination screen. It plants a regime shift with a known onset and asks whether an
online updater (B, C, D-sim, D-rec) recovers from it. The only verdicts are ``cut`` and
``survives``: it can remove a contestant and can never promote one. A survivor still owes the
replay gate. Every threshold comes from a digest-pinned pre-registration with no defaults.
"""

from .prereg import (
    D_PAIR_CHOICES,
    D_PAIR_NO_REPLAY,
    D_PAIR_REPLAY_IF_WITHIN_MARGIN,
    D_PAIR_REPLAY_REGARDLESS,
    D_TYPE_ALL_MUST_PASS,
    D_TYPE_ANY_PASSES,
    D_TYPE_CHOICES,
    PREREG_FORMAT,
    PlantedShift,
    Prereg,
    ShiftBenchRefused,
    canonical_bytes,
    load_pinned,
    parse_json,
    parse_prereg,
    prereg_digest,
    write_pinned,
)

__all__ = [
    "D_PAIR_CHOICES",
    "D_PAIR_NO_REPLAY",
    "D_PAIR_REPLAY_IF_WITHIN_MARGIN",
    "D_PAIR_REPLAY_REGARDLESS",
    "D_TYPE_ALL_MUST_PASS",
    "D_TYPE_ANY_PASSES",
    "D_TYPE_CHOICES",
    "PREREG_FORMAT",
    "PlantedShift",
    "Prereg",
    "ShiftBenchRefused",
    "canonical_bytes",
    "load_pinned",
    "parse_json",
    "parse_prereg",
    "prereg_digest",
    "write_pinned",
]
