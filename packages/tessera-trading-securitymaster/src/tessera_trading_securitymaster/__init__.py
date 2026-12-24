"""In-house, dated security master for the Tessera **Trading** platform only.

Listings, ticker intervals, CIK links, mergers (cash/stock/mixed terms where parsed),
spin-offs, delistings with a reason class, deregistrations, and a versioned, digest-pinned
final-return policy, all stored as dated rows through the connector kit so the hash chain,
releases and cuts apply. Built from a HistoricalData.net library (``symbols.csv`` plus each
price file's first and last trade, plus a gap scan) and SEC EDGAR filer history. A
pre-declared, digest-pinned vendor identity rule splits or flags mixed vendor files and
feeds a vendor defect report.

Scope: registers only under ``tessera.trading.*`` entry points and refuses unless the
``trading`` module is enabled. Ships no vendor file, real data or strategy; the policy
defaults are textbook (Shumway 1997).
"""

from __future__ import annotations

from ._scope import (
    CONNECTOR_IDS,
    DATA_CLASS,
    EDGAR_CONNECTOR_ID,
    MASTER_CONNECTOR_ID,
    MODULE_SCOPE,
    REVIEW_CONNECTOR_ID,
    TRADING_MODULE_ID,
    VENDOR_CONNECTOR_ID,
    ScopeError,
    require_trading_scope,
    security_id,
    trading_scope_problem,
)
from .edgar import EdgarFilingsConnector
from .identity import IDENTITY_RULE, IdentityRule, IdentityRuleError, resolve_identity_rule
from .master import SecurityMaster
from .policy import (
    CONSERVATIVE_POLICY,
    DEFAULT_POLICY,
    FinalReturnPolicy,
    PolicyError,
    resolve_policy,
)
from .returns import HistoricalDataPrices, final_return
from .service import SecmasterError, SecmasterService, restore_hold_active
from .terms import parse_terms
from .vendor import VendorLifecycleConnector

__all__ = [
    "CONNECTOR_IDS",
    "CONSERVATIVE_POLICY",
    "DATA_CLASS",
    "DEFAULT_POLICY",
    "EDGAR_CONNECTOR_ID",
    "IDENTITY_RULE",
    "MASTER_CONNECTOR_ID",
    "MODULE_SCOPE",
    "REVIEW_CONNECTOR_ID",
    "TRADING_MODULE_ID",
    "VENDOR_CONNECTOR_ID",
    "EdgarFilingsConnector",
    "FinalReturnPolicy",
    "HistoricalDataPrices",
    "IdentityRule",
    "IdentityRuleError",
    "PolicyError",
    "ScopeError",
    "SecmasterError",
    "SecmasterService",
    "SecurityMaster",
    "VendorLifecycleConnector",
    "final_return",
    "parse_terms",
    "require_trading_scope",
    "resolve_identity_rule",
    "resolve_policy",
    "restore_hold_active",
    "security_id",
    "trading_scope_problem",
]

# The stored identity report, owner resolutions pinned to it, and the return-path guard.
from .identity_feed import IdentityGuard, IdentityRefused, exclusions  # noqa: E402

__all__ += ["IdentityGuard", "IdentityRefused", "exclusions"]

# The graduation measurement (it reports; the label above stays experimental).
from .calibration import (  # noqa: E402
    CalibrationError,
    CalibrationSample,
    CalibrationThresholds,
    calibration_report,
    load_sample,
    resolve_sample,
)

__all__ += [
    "CalibrationError",
    "CalibrationSample",
    "CalibrationThresholds",
    "calibration_report",
    "load_sample",
    "resolve_sample",
]
