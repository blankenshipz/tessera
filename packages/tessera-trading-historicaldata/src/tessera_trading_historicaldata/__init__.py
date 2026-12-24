"""HistoricalData.net wrappers for the Tessera **Trading** platform only.

Two connectors on Tessera's connector kit (ADR 0199) and dated-row contract, for
HistoricalData.net's published U.S. stock layout (``hdnet.py``; README verified Nov 27, 2026):

* :class:`HistoricalDataArchiveConnector` (``trading.historicaldata.archive``): ingest a
  downloaded library (``symbols.csv``, ``*/manifest.json``, ``day_by_symbol/``,
  ``day_by_date/``, ``minute_by_symbol/``), every data file checked against its manifest's
  size and SHA-256 first. ``configured_csv`` remains as a fallback for other bar files.
* :class:`HistoricalDataHttpConnector` (``trading.historicaldata.http``): subscription sync
  through the purchase's download link (a ``credential-ref:`` secret): manifest first, then
  checksum-verified files.

Scope: registers under ``tessera.trading.connectors``, never core's
``tessera.research_connectors``; Tessera core never imports it; both connectors refuse to be
built for the control API unless the ``trading`` module is enabled. Data class is always
``private_derived`` (licensed vendor data). Ships no link, key or data.

``status.py`` is a read-only archive check (manifest verification and coverage counts;
hashes and counts only), exposed as a Trading plugin route, MCP tool and
``tessera trading historicaldata-status`` (``status_surfaces.py``).

``returns.py`` (split-and-dividend total return, over one day or a span) and ``integrity.py``
(the corporate-action audit and the label-freeze rule) are pure functions over stored values: no
network, no log write.
"""

from __future__ import annotations

from ._common import (
    DATA_CLASS,
    DEFAULT_LICENCE_LABEL,
    MODULE_SCOPE,
    TRADING_MODULE_ID,
    require_trading_scope,
    trading_scope_problem,
)
from .archive import ArchiveRequest, HistoricalDataArchiveConnector
from .discovery import TRADING_CONNECTOR_GROUP, discover_trading_connectors
from .hdnet import COVERAGE_START
from .integrity import (
    IntegrityReport,
    LabelFreezeRefused,
    PriceDay,
    PricedPair,
    audit_corporate_actions,
    label_status,
    price_days,
    priced_pairs,
    require_label_freezable,
    row_exclusion_declaration,
)
from .remote import HistoricalDataHttpConnector, SyncRequest, manifest_path
from .returns import (
    DayEvents,
    ReturnRefused,
    audit_factor,
    event_factor,
    gross_return,
    span_event_factor,
    span_gross_return,
    span_total_return,
    split_multiplier,
    total_return,
)
from .status import ArchiveStatusError, archive_status

__all__ = [
    "COVERAGE_START",
    "DATA_CLASS",
    "DEFAULT_LICENCE_LABEL",
    "MODULE_SCOPE",
    "TRADING_CONNECTOR_GROUP",
    "TRADING_MODULE_ID",
    "ArchiveRequest",
    "ArchiveStatusError",
    "DayEvents",
    "HistoricalDataArchiveConnector",
    "HistoricalDataHttpConnector",
    "IntegrityReport",
    "LabelFreezeRefused",
    "PriceDay",
    "PricedPair",
    "ReturnRefused",
    "SyncRequest",
    "archive_status",
    "audit_corporate_actions",
    "audit_factor",
    "discover_trading_connectors",
    "event_factor",
    "gross_return",
    "label_status",
    "manifest_path",
    "price_days",
    "priced_pairs",
    "require_label_freezable",
    "require_trading_scope",
    "row_exclusion_declaration",
    "span_event_factor",
    "span_gross_return",
    "span_total_return",
    "split_multiplier",
    "total_return",
    "trading_scope_problem",
]
