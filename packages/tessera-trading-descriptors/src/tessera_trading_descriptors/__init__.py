"""Point-in-time per-name descriptors for the Tessera Trading module.

A pure library: no I/O, vendor data, broker or order code. ``inputs`` turns company facts,
identities and market data into dated rows, ``fundamentals`` and ``market`` read them as known at
one time, ``descriptors`` computes market cap, sector, beta, value and margins with a reason for
every gap, and ``coverage`` counts the gaps by year.
"""

from __future__ import annotations

from tessera_connector_edgar import UNMAPPED
from tessera_trading_panel import BetaRule

from ._common import DescriptorRefused
from .coverage import CoverageReport, CoverageRow, coverage_report
from .descriptors import (
    DESCRIPTOR_FIELDS,
    DescriptorSet,
    DescriptorValue,
    NameDescriptors,
    compute_descriptors,
    descriptor_history,
)
from .inputs import DescriptorInputs, FactRow, IdentityRecord, entity_of_cik
from .rules import DescriptorRule

__all__ = [
    "DESCRIPTOR_FIELDS",
    "UNMAPPED",
    "BetaRule",
    "CoverageReport",
    "CoverageRow",
    "DescriptorInputs",
    "DescriptorRefused",
    "DescriptorRule",
    "DescriptorSet",
    "DescriptorValue",
    "FactRow",
    "IdentityRecord",
    "NameDescriptors",
    "compute_descriptors",
    "coverage_report",
    "descriptor_history",
    "entity_of_cik",
]
