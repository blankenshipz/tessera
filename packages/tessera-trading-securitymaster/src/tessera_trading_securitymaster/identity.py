"""The vendor identity rule: when a vendor price file is split, excluded or sent to review.

A vendor file is not proof of one security (adversarial review B1): a recycled ticker can
hold two companies with a multi-year hole between them, an ETF's rows can head a common
stock's file, a delisted file can carry rows after its delisting date, and the vendor
``type`` is last-known and sometimes wrong. The edges index therefore records every long
gap between priced rows (``vendor.py``), EDGAR records each filer's filing span
(``edgar.py``), and the resolver (``master.py``) applies **one pre-declared rule** to them.

The rule is data: named, versioned and digest-pinned (``IDENTITY_RULE.ref`` is
``{rule_id}-v{version}@{sha256}``), so a plan can cite the exact rule written before any
return is read, and the defect report carries the same digest. Identity is decided per security,
never per issuer (CIK) alone and never on a symbol alone: a split needs CIK, name or FIGI
evidence (an EDGAR span that excludes one side, or another lifecycle with a different
identity holding the symbol on that side). Without it, a gap stays one security, flagged
``identity_gap``, and goes to review. The vendor ``type`` is advisory: a type that
disagrees with name or EDGAR evidence is the flag ``vendor_type_conflict``, never a filter.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._scope import digest

# The edges index lists every gap longer than this many skipped weekdays (a trading-day
# proxy: the scan has no exchange calendar). The rule's threshold may not go below it.
GAP_SCAN_WEEKDAYS = 30

# Reason codes a defect report can carry (closed vocabulary).
IDENTITY_CODES = (
    "identity_split",
    "identity_gap",
    "edgar_span_conflict",
    "rows_after_delisting",
    "price_jump_across_gap",
    "vendor_type_conflict",
    "identity_unscanned",
)
ACTIONS = ("split", "excluded", "needs_review")
# Codes whose action the rule may set to "excluded"; the rest are advisory (review only).
EXCLUDABLE = frozenset({"identity_gap", "edgar_span_conflict", "rows_after_delisting"})
SPLIT_EVIDENCE = (
    "edgar_first_filing_after_gap",
    "edgar_terminal_before_gap",
    "other_lifecycle_claims_side",
)
PERIODIC_FORMS = (
    "10-K",
    "10-K405",
    "10-KSB",
    "10-Q",
    "10-QSB",
    "20-F",
    "40-F",
)
FUND_FORMS = (
    "N-CSR",
    "N-CSRS",
    "N-PORT",
    "NPORT-P",
    "NPORT-EX",
    "N-Q",
    "N-CEN",
    "N-1A",
    "N-8A",
    "485APOS",
    "485BPOS",
    "497",
    "497K",
)
_FUND_NAME = re.compile(r"\b(etf|etn|exchange[- ]traded|fund)\b", re.IGNORECASE)


class IdentityRuleError(ValueError):
    """A rule ref that does not pin, or a rule that does not validate."""


class IdentityRule(BaseModel):
    """Thresholds and actions of the vendor identity check (all pre-declared)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_id: str = "secmaster-vendor-identity"
    version: int = 1
    # A gap is "long" when more than this many weekdays are skipped between priced rows.
    gap_trading_days: int = Field(default=GAP_SCAN_WEEKDAYS, ge=GAP_SCAN_WEEKDAYS)
    trading_day_basis: str = "weekdays"
    # |ln(close after / close before)| above this across a long gap is a price jump.
    max_abs_log_jump: float = Field(default=0.7, gt=0)
    # Priced rows more than this many days after the vendor's delisting date are a defect.
    rows_after_delisting_days: int = Field(default=0, ge=0)
    # A priced span may start this long before the CIK's first EDGAR filing ("materially").
    edgar_start_slack_days: int = Field(default=180, ge=0)
    # ... and run this long after its terminal filing (Form 25 precedes the delisting).
    edgar_terminal_slack_days: int = Field(default=30, ge=0)
    terminal_forms: tuple[str, ...] = ("25", "25-NSE", "15-12B")
    fund_types: tuple[str, ...] = ("ETF", "ETN", "ETP", "ETV", "FUND", "CEF")
    split_evidence: tuple[str, ...] = SPLIT_EVIDENCE
    actions: dict[str, str] = Field(
        default_factory=lambda: {
            "identity_split": "split",
            "identity_gap": "needs_review",
            "edgar_span_conflict": "needs_review",
            "rows_after_delisting": "needs_review",
            "price_jump_across_gap": "needs_review",
            "vendor_type_conflict": "needs_review",
            "identity_unscanned": "needs_review",
        }
    )

    @model_validator(mode="after")
    def _check(self) -> IdentityRule:
        if self.trading_day_basis != "weekdays":
            raise ValueError("trading_day_basis must be weekdays (no calendar is available)")
        if set(self.actions) != set(IDENTITY_CODES):
            raise ValueError(f"actions must name exactly {sorted(IDENTITY_CODES)}")
        if self.actions["identity_split"] != "split":
            raise ValueError("identity_split's action is split")
        for code, action in self.actions.items():
            if code == "identity_split":
                continue
            allowed = ("needs_review", "excluded") if code in EXCLUDABLE else ("needs_review",)
            if action not in allowed:
                raise ValueError(f"{code}'s action must be one of {allowed}")
        if not set(self.split_evidence) <= set(SPLIT_EVIDENCE):
            raise ValueError(f"split_evidence must be drawn from {SPLIT_EVIDENCE}")
        return self

    def content(self) -> dict[str, Any]:
        out = self.model_dump(mode="json")
        out["actions"] = dict(sorted(out["actions"].items()))
        return out

    @property
    def digest(self) -> str:
        return digest(self.content())

    @property
    def ref(self) -> str:
        return f"{self.rule_id}-v{self.version}@{self.digest}"

    def action(self, code: str) -> str:
        return self.actions[code]


IDENTITY_RULE = IdentityRule()
BUILTIN_RULES = {IDENTITY_RULE.ref: IDENTITY_RULE}


def resolve_identity_rule(ref: str | None) -> IdentityRule:
    """The rule a ref pins (None: the built-in rule). A ref must match its digest."""
    if ref is None:
        return IDENTITY_RULE
    rule = BUILTIN_RULES.get(ref)
    if rule is None:
        raise IdentityRuleError(f"identity_rule_unknown: no identity rule {ref!r}")
    return rule


# -- calendar helpers ------------------------------------------------------------------


def weekdays_between(before: str, after: str) -> int:
    """Weekdays strictly between two days (the trading days a gap skips, roughly)."""
    a, b = date.fromisoformat(before), date.fromisoformat(after)
    span = (b - a).days - 1
    if span <= 0:
        return 0
    weeks, rest = divmod(span, 7)
    count = weeks * 5
    for offset in range(1, rest + 1):
        if (a + timedelta(days=weeks * 7 + offset)).weekday() < 5:
            count += 1
    return count


def shift(day_text: str, days: int) -> str:
    return (date.fromisoformat(day_text) + timedelta(days=days)).isoformat()


def log_return(before: Any, after: Any) -> float | None:
    try:
        a, b = float(before), float(after)
    except (TypeError, ValueError):
        return None
    if a <= 0 or b <= 0 or not (math.isfinite(a) and math.isfinite(b)):
        return None
    return math.log(b / a)


def fund_like_name(name: str) -> bool:
    return bool(name) and _FUND_NAME.search(name) is not None


# -- EDGAR spans -----------------------------------------------------------------------


@dataclass
class FilerSpan:
    """A filer's EDGAR filing span, aggregated over its submissions pages."""

    first_filed: str | None = None  # only when every page was read
    last_filed: str | None = None
    complete: bool = False
    last_periodic: str | None = None
    periodic_forms: int = 0
    fund_forms: int = 0
    pages: list[str] = field(default_factory=list)

    @property
    def operating(self) -> bool:
        return self.periodic_forms > 0 and self.fund_forms == 0


def filer_span(spans: dict[str, dict[str, Any]]) -> FilerSpan | None:
    """Aggregate ``edgar.filing_span`` facts (one per submissions page) for one CIK."""
    if not spans:
        return None
    main = [s for page, s in spans.items() if "-submissions-" not in page]
    expected = max((int(s.get("pages_expected") or 0) for s in main), default=None)
    older = [page for page in spans if "-submissions-" in page]
    complete = bool(main) and expected is not None and len(older) >= expected
    firsts = [s["first_filed"] for s in spans.values() if s.get("first_filed")]
    lasts = [s["last_filed"] for s in spans.values() if s.get("last_filed")]
    periodic = [s["last_periodic"] for s in spans.values() if s.get("last_periodic")]
    return FilerSpan(
        first_filed=min(firsts) if (firsts and complete) else None,
        last_filed=max(lasts) if lasts else None,
        complete=complete,
        last_periodic=max(periodic) if periodic else None,
        periodic_forms=sum(int(s.get("periodic_forms") or 0) for s in spans.values()),
        fund_forms=sum(int(s.get("fund_forms") or 0) for s in spans.values()),
        pages=sorted(spans),
    )


def spans_before(spans: dict[str, dict[str, Any]], day_text: str) -> dict[str, dict[str, Any]]:
    """Filing-span facts read on or after ``day_text``, cut to what they prove about filings
    before it (a date seal). ``last_periodic`` goes even when it is earlier: a last date also says
    that none followed it. The form counts carry no dates; a page's are kept unless all of the
    page is later."""
    out = {}
    for page, span in spans.items():
        if (span.get("first_filed") or day_text) < day_text:
            out[page] = {**span, "last_filed": None, "last_periodic": None}
        else:
            out[page] = {"pages_expected": span.get("pages_expected")}
    return out


def terminal_filing(filings: list[Any], span: FilerSpan | None, rule: IdentityRule) -> Any:
    """The filer's last listing-ending filing, unless a periodic report follows it (then
    the ending was another class's, or the issuer relisted)."""
    endings = [f for f in filings if f.form in rule.terminal_forms]
    if not endings:
        return None
    last = max(endings, key=lambda f: (f.filed, f.accession))
    if span is not None and span.last_periodic is not None and span.last_periodic > last.filed:
        return None
    return last
