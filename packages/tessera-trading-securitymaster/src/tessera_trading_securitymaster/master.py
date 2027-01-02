"""The resolver: dated facts -> securities, ticker intervals, events and delisting reasons.

Everything here is a pure function of the rows visible ``as_of`` a time in the vendor,
EDGAR and review logs. A query never reads a row whose ``known_at`` is later than its
``as_of``, so no merger term, filing or owner decision leaks backwards. ``on`` (a calendar
day) and ``as_of`` (an information cut) are different things: ``universe(on=2010-06-01,
as_of=now)`` lists who was listed on that day using everything known now, dead names
included; ``final_return(as_of=T)`` uses only what was known at ``T``.

Identity: a security is one listing chain. Its id is ``sm_`` + a hash of its anchor, the
first symbol and first day of its first vendor lifecycle, so a symbol reused by another
company later gets a different id. Lifecycles are chained when the vendor links them
(``symbol_history``), when a ``renamed`` row shares a FIGI/CIK with a lifecycle whose
history holds its symbol, or (medium confidence) when one CIK ends one lifecycle and starts
another within ``LINK_GAP_DAYS`` without overlap.

Before chaining, every vendor lifecycle goes through the vendor identity check
(``identity.py``, review B1): a long gap between priced rows splits the file into separate
securities when CIK, name or FIGI evidence changes across it, and is otherwise flagged
``identity_gap`` for review; EDGAR span conflicts, rows after the delisting date, price
jumps across gaps and vendor-type conflicts are flagged. ``defect_report()`` lists every
flagged file under the rule's digest.

Vendor confidence: facts from a ``symbols.csv`` no manifest verified are ``medium`` (also when
an older log says ``high``), and a *provisional* lifecycle (a library without ``symbols.csv``)
is ``low`` throughout and flagged ``symbols_missing`` for review.

``sealed_from`` (a day) clamps a master for the date seal (ADR 0345). The files are resolved
twice. The full pass, over everything, only fixes the ids. The shown pass resolves the files
again from facts dated before that day, and is what answers show: each file is cut to them first
(``_before_seal``: one that had not ended reads as listed, one that starts later is absent, later
gaps, symbols and rows are gone), then linked to EDGAR through what EDGAR's tickers said before
that day, then split, flagged and chained against the other files so cut and the filings filed
before that day (``_filers_before_seal``). So no answer says what happened inside or after the
window. Attributes that carry no date of their own (name, type, exchange, FIGI, a vendor CIK)
stay the vendor's last known ones, as they do in an event-bounded cut.

A security that starts where one starts in the full record has that one's id. Any other start (a
part of a file or chain that only later evidence joins) gets its own anchor's id, which the full
record does not have. A piece only later evidence split off is absent, as its file is shown
whole. The names of a vendor file that had not ended before that day (they can carry its delisting
date) are never shown, not even on a piece of it that ended earlier.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

from tessera_trading_historicaldata.hdnet import (
    COVERAGE_START,
    ENTITY,
    LIFECYCLE_ENTITY,
)

from tessera_control.dated_rows import DatedRow, DatedRowLog

from ._scope import digest, event_day, later, security_id
from .identity import (
    GAP_SCAN_WEEKDAYS,
    IDENTITY_RULE,
    FilerSpan,
    IdentityRule,
    filer_span,
    fund_like_name,
    log_return,
    shift,
    spans_before,
    terminal_filing,
    weekdays_between,
)
from .policy import DEFAULT_POLICY, FinalReturnPolicy
from .terms import DEAL_RETURN_IMPLAUSIBLE, FILER_IS_ACQUIRER, implausible_deal_return

FAR_FUTURE = "2999-12-31T23:59:59Z"
DEFECT_REPORT_VERSION = "secmaster-vendor-defects-v1"
LINK_GAP_DAYS = 5
MERGER_LOOKBACK_DAYS = 400
# A target's closing 8-K is due four business days after the deal closes, which is when its
# listing ends. An 8-K further from the last listed day is not taken as that closing.
TARGET_CLOSE_DAYS = 15
# Defined terms a document uses for a party: they name nobody.
_PARTY_WORDS = frozenset(
    {"parent", "buyer", "purchaser", "acquirer", "acquiror", "offeror", "registrant", "issuer"}
    | {"holdco", "merger sub", "parent merger sub", "seller"}
)
_SUFFIX = re.compile(
    r"\b(incorporated|inc|corporation|corp|company|co|limited|ltd|plc|holdings?|group|the|n\.?v|"
    r"s\.?a|l\.?p|llc)\b\.?"
)


# -- facts -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Cited:
    value: Any
    known_at: str
    cite: str
    confidence: str = "high"


@dataclass
class Lifecycle:
    entity: str
    symbol: str = ""
    status: str = ""
    name: str = ""
    type: str = ""
    exchange: str = ""
    cik: Cited | None = None
    figi: str = ""
    history: list[tuple[str, str]] = field(default_factory=list)
    delisted_at: str | None = None
    confidence: str = "high"  # of the vendor's descriptive facts (``_facts_confidence``)
    provisional: str | None = None  # download time of the snapshot that had no symbols.csv
    # Identity flags whose evidence is dated: code -> its earliest evidence day.
    flag_days: dict[str, str] = field(default_factory=dict)
    vendor_cik: bool = False  # the CIK is the vendor's own, not linked through EDGAR
    masked_entity: str = ""  # shown instead of ``entity``, whose name can carry a sealed day
    first_trade: Cited | None = None  # value: close; cite: file#line; date in .day
    first_day: str | None = None
    last_trade: Cited | None = None
    last_day: str | None = None
    seen: str | None = None
    known_at: str = ""
    cite: str = ""
    scan: dict[str, Any] | None = None  # the edges index's identity scan of the file
    scan_sha: str = ""
    gaps: list[dict[str, Any]] = field(default_factory=list)
    # A piece of a split vendor file: the vendor lifecycle and the days it covers.
    vendor_entity: str = ""
    segment: tuple[str, str] | None = None
    file_end: str | None = None  # under a date seal: the ``end`` the full record has for the file
    flags: list[str] = field(default_factory=list)
    excluded: bool = False
    # The opaque bar entity (historicaldata.net:lc:...) of the vendor day file, from the
    # edges index (``vendor.price_entity``); a split piece inherits it from its file.
    price_entity: str = ""
    # The same for the lifecycle's minute file (``vendor.price_entity``, dimension ``1m``),
    # when the library holds one: a minute file's first row can fall on another day, so its
    # opaque entity can differ from the day file's.
    minute_price_entity: str = ""
    # The earliest-dated symbol and day in the log's per-column rows, when the latest snapshot
    # starts otherwise: the security id stays on it, so a start corrected to a later day, or
    # withdrawn, moves no id. A start corrected to an earlier day, or another first symbol on
    # the same day, still moves it.
    anchor_since: tuple[str, str] | None = None

    @property
    def public_entity(self) -> str:
        """The entity name answers may show."""
        return self.masked_entity or self.entity

    @property
    def source_entity(self) -> str:
        """The vendor lifecycle (and legacy price-file entity) this lifecycle reads."""
        return self.vendor_entity or self.entity

    @property
    def price_entities(self) -> tuple[str, ...]:
        """Every entity this lifecycle's daily bars may sit under, newest form first: the
        indexed opaque lifecycle (archive connector version 3), then the legacy vendor
        lifecycle (versions 1-2).

        The opaque name is never guessed: the archive hashes the file's first row of any
        kind (an event-only row included), which the index's first *priced* day does not
        give. A lifecycle from an edges index without ``price_entity`` is flagged
        ``price_entity_unindexed`` instead (``price_unindexed``); rebuild the index."""
        opaque = self.price_entity
        if opaque and opaque != self.source_entity:
            return (opaque, self.source_entity)
        return (self.source_entity,)

    @property
    def price_unindexed(self) -> bool:
        """A vendor price file is indexed (``first_trade``) but its opaque bar entity is not
        (an edges index older than v3): closes the archive wrote under connector version 3
        cannot be found for it."""
        return (
            self.first_trade is not None
            and not self.price_entity
            and bool(_legacy_symbol(self.source_entity))
        )

    def covers_prices_on(self, on: str) -> bool:
        return self.segment is None or self.segment[0] <= on <= self.segment[1]

    @property
    def start(self) -> str:
        if self.history:
            return self.history[0][1]
        return self.first_day or COVERAGE_START

    @property
    def end(self) -> str | None:
        """Last listed day, or None while listed."""
        if self.status == "active":
            return None
        return self.delisted_at or self.last_day

    @property
    def anchor(self) -> str:
        if self.anchor_since is not None:
            return ":".join(self.anchor_since)
        first = self.history[0][0] if self.history else self.symbol
        return f"{first}:{self.start}"


@dataclass
class Filing:
    cik: str
    accession: str
    form: str
    filed: str
    items: tuple[str, ...]
    known_at: str
    cite: str
    terms: dict[str, Any] = field(default_factory=dict)
    terms_known_at: str | None = None
    terms_confidence: str | None = None
    terms_needs_review: bool = True
    terms_notes: str = ""

    def has(self, item: str) -> bool:
        return self.form.startswith("8-K") and item in self.items


@dataclass
class Filer:
    cik: str
    name: str = ""
    tickers: tuple[str, ...] = ()
    exchanges: tuple[str, ...] = ()
    former_names: list[tuple[str, str]] = field(default_factory=list)
    filings: list[Filing] = field(default_factory=list)
    known_at: str = ""
    spans: dict[str, dict[str, Any]] = field(default_factory=dict)  # per submissions page
    spans_known_at: str | None = None
    names_known_at: str | None = None  # of ``name`` and ``former_names``


@dataclass
class Event:
    kind: str
    day: str
    details: dict[str, Any]
    known_at: str
    cites: tuple[str, ...]
    confidence: str
    needs_review: bool
    item_id: str = ""
    notes: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "date": self.day,
            "details": dict(sorted(self.details.items())),
            "known_at": self.known_at,
            "cites": list(self.cites),
            "confidence": self.confidence,
            "needs_review": self.needs_review,
            "item_id": self.item_id,
            "notes": list(self.notes),
        }


@dataclass
class TickerInterval:
    symbol: str
    start: str
    end: str | None
    known_at: str
    cite: str
    confidence: str = "high"

    def covers(self, on: str) -> bool:
        return self.start <= on and (self.end is None or on <= self.end)

    def to_json(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "start": self.start,
            "end": self.end,
            "known_at": self.known_at,
            "cite": self.cite,
            "confidence": self.confidence,
        }


@dataclass
class Security:
    security_id: str
    anchor: str
    lifecycles: list[Lifecycle]
    cik: Cited | None = None
    tickers: list[TickerInterval] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    excluded: bool = False

    @property
    def vendor_confidence(self) -> str:
        return _weakest(lc.confidence for lc in self.lifecycles)

    @property
    def first(self) -> Lifecycle:
        return self.lifecycles[0]

    @property
    def last(self) -> Lifecycle:
        return self.lifecycles[-1]

    @property
    def start(self) -> str:
        return self.first.first_day or self.first.start

    @property
    def end(self) -> str | None:
        return self.last.end

    @property
    def exchange(self) -> str:
        return self.last.exchange

    @property
    def name(self) -> str:
        return self.last.name

    @property
    def terminal(self) -> Event | None:
        for event in self.events:
            if event.kind == "delisting":
                return event
        return None

    @property
    def known_at(self) -> str:
        times = [lc.known_at for lc in self.lifecycles] + [e.known_at for e in self.events]
        return max(t for t in times if t)

    def listed_on(self, on: str) -> bool:
        return self.start <= on and (self.end is None or on <= self.end)

    def ticker_on(self, on: str) -> str | None:
        for interval in self.tickers:
            if interval.covers(on):
                return interval.symbol
        return None

    def summary(self) -> dict[str, Any]:
        terminal = self.terminal
        return {
            "security_id": self.security_id,
            "anchor": self.anchor,
            "name": self.name,
            "exchange": self.exchange,
            "exchange_basis": "vendor_last_known",
            "cik": None if self.cik is None else self.cik.value,
            "cik_confidence": None if self.cik is None else self.cik.confidence,
            "figi": self.last.figi or None,
            "listing": {"start": self.start, "end": self.end},
            "tickers": [t.to_json() for t in self.tickers],
            "lifecycles": [lc.public_entity for lc in self.lifecycles],
            "status": "listed" if self.end is None else "ended",
            "end_reason": None if terminal is None else terminal.details.get("reason"),
            "flags": list(self.flags),
            "excluded": self.excluded,
            "vendor_confidence": self.vendor_confidence,
            "known_at": self.known_at,
        }


# -- reading the logs --------------------------------------------------------------------


def _attrs(row: DatedRow) -> dict[str, str]:
    return dict(row.attributes)


def _rows(log: DatedRowLog | None, as_of: str | None) -> list[DatedRow]:
    if log is None:
        return []
    return [view.row for view in log.as_of(as_of or FAR_FUTURE)]


def _legacy_symbol(entity: str) -> str:
    """``SYM`` of a legacy vendor entity ``historicaldata.net:SYM[@delisted:DATE]``; "" for
    any other form (renamed rows, opaque entities)."""
    if not entity.startswith(ENTITY) or entity.startswith(LIFECYCLE_ENTITY):
        return ""
    name = entity[len(ENTITY) :]
    symbol, _, rest = name.partition("@")
    if rest and not rest.startswith("delisted:"):
        return ""
    return symbol if ":" not in symbol else ""


_RANK = {"low": 0, "medium": 1, "high": 2}


def _weakest(values: Iterable[str]) -> str:
    return min(values, key=lambda value: _RANK.get(value, 0), default="high")


def _vendor_confidence(attrs: Mapping[str, str]) -> str:
    """A vendor row's confidence. A ``symbols.csv`` fact is at most ``medium`` unless its row
    says a manifest verified the file: connector versions 1-2 wrote ``high`` without checking,
    and a re-ingest of an equal value keeps the old row."""
    stated = attrs.get("confidence", "low")
    if ":symbols.csv#" in attrs.get("cite", "") and attrs.get("vendor_verified") != "manifest":
        return _weakest((stated, "medium"))
    return stated


def _facts_confidence(lc: Lifecycle, listed: list[str], named: list[str]) -> str:
    """A lifecycle's descriptive confidence from its ``symbols.csv`` rows (``listed``) and the
    rows read from a price file's name (``named``, an earlier or current provisional build)."""
    if lc.provisional is not None:
        return "low"
    if listed:
        return _weakest(listed)
    # symbols.csv has since confirmed the same values, which keeps the older rows; whether a
    # manifest verified it is not on them.
    return "medium" if named else "high"


def _apply_snapshot(lc: Lifecycle, row: DatedRow) -> None:
    """Replace what the per-column rows add up to with the vendor's latest whole row.

    Those rows are keyed on dates and skip blank cells, so a corrected date or a withdrawn CIK
    or name leaves the old fact visible beside the new one (or alone)."""
    facts = json.loads(str(row.value))
    attrs = _attrs(row)
    for name in ("symbol", "status", "name", "type", "exchange", "figi"):
        setattr(lc, name, facts[name])
    lc.delisted_at = facts["delisted_at"] or None
    lc.cite = attrs.get("cite", "")
    if not facts["cik"]:
        lc.cik, lc.vendor_cik = None, False
    elif lc.cik is None or lc.cik.value != facts["cik"]:
        lc.cik = Cited(facts["cik"], row.known_at, lc.cite, _vendor_confidence(attrs))
        lc.vendor_cik = True
    first = lc.history[0] if lc.history else None
    lc.history = [(symbol, since) for symbol, since in facts["history"]]
    if first is not None and lc.history[:1] != [first]:
        lc.anchor_since = first


def read_lifecycles(rows: Iterable[DatedRow]) -> dict[str, Lifecycle]:
    found: dict[str, Lifecycle] = {}
    listed: dict[str, list[str]] = defaultdict(list)
    named: dict[str, list[str]] = defaultdict(list)
    snapshots: dict[str, DatedRow] = {}
    for row in rows:
        if not row.field.startswith("vendor."):
            continue
        lc = found.setdefault(row.entity, Lifecycle(row.entity))
        lc.known_at = later(lc.known_at or None, row.known_at) or row.known_at
        attrs = _attrs(row)
        name = row.field.removeprefix("vendor.")
        if name == "seen":
            lc.seen = later(lc.seen, row.event_time)
        elif name == "snapshot":
            snapshots[row.entity] = row
            listed[row.entity].append(_vendor_confidence(attrs))
        elif name == "symbols_missing":
            lc.provisional = later(lc.provisional, row.event_time)
        elif name in ("symbol", "status", "name", "type", "exchange", "figi"):
            setattr(lc, name, str(row.value))
            from_symbols = ":symbols.csv#" in attrs.get("cite", "")
            (listed if from_symbols else named)[row.entity].append(_vendor_confidence(attrs))
            if name == "symbol" and (from_symbols or not lc.cite):
                lc.cite = attrs.get("cite", "")
        elif name == "cik":
            lc.cik = Cited(
                str(row.value), row.known_at, attrs.get("cite", ""), _vendor_confidence(attrs)
            )
            lc.vendor_cik = True
        elif name == "symbol_since":
            lc.history.append((str(row.value), event_day(row.event_time)))
        elif name == "delisted_at":
            lc.delisted_at = str(row.value)
        elif name == "price_entity":
            if row.dimension == "1m":
                lc.minute_price_entity = str(row.value)
            else:
                lc.price_entity = str(row.value)
        elif name == "first_trade":
            lc.first_trade = Cited(row.value, row.known_at, attrs.get("cite", ""))
            lc.first_day = event_day(row.event_time)
        elif name == "last_trade":
            lc.last_trade = Cited(row.value, row.known_at, attrs.get("cite", ""))
            lc.last_day = event_day(row.event_time)
        elif name == "scan":
            lc.scan = json.loads(str(row.value))
            lc.scan_sha = attrs.get("file_sha256", "")
        elif name == "gap":
            gap = json.loads(str(row.value))
            gap |= {
                "cite": attrs.get("cite", ""),
                "known_at": row.known_at,
                "sha": attrs.get("file_sha256", ""),
            }
            lc.gaps.append(gap)
    for lc in found.values():
        lc.history.sort(key=lambda pair: pair[1])
        snapshot = snapshots.get(lc.entity)
        if snapshot is not None:
            _apply_snapshot(lc, snapshot)
        # Only the latest snapshot decides: a later download with symbols.csv ends it.
        if lc.provisional != lc.seen:
            lc.provisional = None
        lc.confidence = _facts_confidence(lc, listed[lc.entity], named[lc.entity])
        # Only gaps of the file the latest scan read (a re-delivered file replaces them).
        lc.gaps = sorted(
            (g for g in lc.gaps if lc.scan is not None and g["sha"] == lc.scan_sha),
            key=lambda g: g["before"]["date"],
        )
    latest = max((lc.seen for lc in found.values() if lc.seen), default=None)
    if latest is not None:
        # Only the latest vendor snapshot counts: a re-filed lifecycle is not counted twice.
        found = {k: lc for k, lc in found.items() if lc.seen == latest}
    return found


def read_filers(rows: Iterable[DatedRow]) -> tuple[dict[str, Filer], dict[str, Cited]]:
    filers: dict[str, Filer] = {}
    tickers: dict[str, tuple[str, Cited]] = {}
    docs: dict[str, dict[str, Any]] = defaultdict(dict)
    doc_meta: dict[str, tuple[str, str, bool, str]] = {}
    for row in rows:
        attrs = _attrs(row)
        if row.field == "edgar.ticker_cik":
            ticker = row.entity.removeprefix("sec-ticker:")
            stamp = row.event_time
            held = tickers.get(ticker)
            if held is None or held[0] < stamp:
                tickers[ticker] = (stamp, Cited(str(row.value), row.known_at, attrs["cite"]))
            continue
        if not row.entity.startswith("sec-cik:"):
            continue
        cik = row.entity.removeprefix("sec-cik:")
        filer = filers.setdefault(cik, Filer(cik))
        filer.known_at = later(filer.known_at or None, row.known_at) or row.known_at
        if row.field == "edgar.name":
            filer.name = str(row.value)
            filer.names_known_at = later(filer.names_known_at, row.known_at)
        elif row.field == "edgar.tickers":
            filer.tickers = tuple(t for t in str(row.value).split("|") if t)
        elif row.field == "edgar.exchanges":
            filer.exchanges = tuple(e for e in str(row.value).split("|") if e)
        elif row.field == "edgar.filing_span":
            filer.spans[row.dimension] = json.loads(str(row.value))
            filer.spans_known_at = later(filer.spans_known_at, row.known_at)
        elif row.field == "edgar.former_name":
            filer.former_names.append((str(row.value), event_day(row.event_time)))
            filer.names_known_at = later(filer.names_known_at, row.known_at)
        elif row.field == "edgar.filing":
            filer.filings.append(
                Filing(
                    cik=cik,
                    accession=row.dimension,
                    form=str(row.value),
                    filed=event_day(row.event_time),
                    items=tuple(i for i in attrs.get("items", "").split(",") if i),
                    known_at=row.known_at,
                    cite=attrs.get("cite", ""),
                )
            )
        elif row.field.startswith("edgar.doc."):
            docs[row.dimension][row.field.removeprefix("edgar.doc.")] = row.value
            doc_meta[row.dimension] = (
                row.known_at,
                attrs.get("confidence", "low"),
                attrs.get("needs_review", "true") == "true",
                attrs.get("notes", ""),
            )
    for filer in filers.values():
        for filing in filer.filings:
            if filing.accession in docs:
                filing.terms = docs[filing.accession]
                known, confidence, review, notes = doc_meta[filing.accession]
                filing.terms_known_at = known
                filing.terms_confidence = confidence
                filing.terms_needs_review = review
                filing.terms_notes = notes
        filer.filings.sort(key=lambda f: (f.filed, f.accession))
    return filers, {ticker: cited for ticker, (_, cited) in tickers.items()}


@dataclass(frozen=True)
class Resolution:
    item_id: str
    kind: str
    values: dict[str, Any]
    known_at: str
    cite: str


def read_resolutions(rows: Iterable[DatedRow]) -> tuple[dict[str, Resolution], list[DatedRow]]:
    found: dict[str, Resolution] = {}
    policies: list[DatedRow] = []
    for row in rows:
        if row.field == "review.resolution":
            values = json.loads(str(row.value))
            found[row.dimension] = Resolution(
                row.dimension,
                str(values.pop("kind", "")),
                values,
                row.known_at,
                f"review:{row.payload_sha256[:16]}",
            )
        elif row.field == "policy.approved":
            policies.append(row)
    return found, policies


# -- building ----------------------------------------------------------------------------


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _shift(day_text: str, days: int) -> str:
    return (date.fromisoformat(day_text) + timedelta(days=days)).isoformat()


def normal_name(name: str) -> str:
    lowered = _SUFFIX.sub(" ", name.lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def _touches(piece: Lifecycle, scope: Any, pieces: list[Lifecycle]) -> bool:
    if scope == "all":
        return True
    if scope == "last":
        return piece is pieces[-1]
    kind, *values = scope
    if kind == "piece":
        return piece.entity == values[0]
    low, high = piece.first_day or "", piece.last_day or "9999-12-31"
    return any(low <= value <= high for value in values)


def _identity_differs(a: Lifecycle, b: Lifecycle) -> list[str]:
    """Which security-level identifiers of two lifecycles disagree (both present)."""
    why = []
    if a.figi and b.figi and a.figi != b.figi:
        why.append("figi")
    if a.cik and b.cik and a.cik.value != b.cik.value:
        why.append("cik")
    left, right = normal_name(a.name), normal_name(b.name)
    if left and right and left != right:
        why.append("name")
    return why


def _symbol_on(lc: Lifecycle, on: str) -> str:
    held = [symbol for symbol, since in lc.history if since <= on]
    if held:
        return held[-1]
    return lc.history[0][0] if lc.history else lc.symbol


def _intervals(lc: Lifecycle) -> list[tuple[str, str, str | None]]:
    """The symbol intervals a lifecycle claims (vendor history, else its own rows)."""
    history = lc.history or [(lc.symbol, lc.first_day or lc.start)]
    out = []
    for i, (symbol, since) in enumerate(history):
        end = _shift(history[i + 1][1], -1) if i + 1 < len(history) else lc.end
        out.append((symbol, since, end))
    return out


def _slice_history(
    history: list[tuple[str, str]], start: str, end: str, first: bool
) -> list[tuple[str, str]]:
    """The part of a vendor symbol history that falls in one piece ``[start, end]``."""
    if not history:
        return []
    if first:
        return [(s, d) for s, d in history if d <= end] or [(history[0][0], start)]
    prior = [s for s, d in history if d <= start]
    head = prior[-1] if prior else history[0][0]
    kept = [(s, d) for s, d in history if start < d <= end]
    if kept and kept[0][0] == head:
        kept = kept[1:]
    return [(head, start), *kept]


def _without_price(point: dict[str, Any] | None) -> dict[str, Any] | None:
    """A scanned row (date, line) without its close: the defect report carries no prices."""
    if point is None:
        return None
    return {k: v for k, v in point.items() if k != "close"}


def _gap_without_prices(gap: dict[str, Any] | None) -> dict[str, Any] | None:
    if gap is None:
        return None
    return {k: _without_price(v) if k in ("before", "after") else v for k, v in gap.items()}


def _filed_during(filer: Filer, lc: Lifecycle) -> bool:
    """Whether the filer's known filings span any part of a lifecycle's listed days.

    Every page that was read counts, and only those: the check fails closed. With no filing on
    record, or with only recent pages read that start after the listing ended, the answer is
    False although an unread page might show an overlap. The link is then refused, not guessed."""
    days = [f.filed for f in filer.filings]
    for span in filer.spans.values():
        days += [span[key] for key in ("first_filed", "last_filed") if span.get(key)]
    if not days:
        return False
    return min(days) <= (lc.end or FAR_FUTURE) and max(days) >= (lc.first_day or lc.start)


def _deal_side(filing: Filing, own_names: set[str], end: str, *, closing: bool) -> str:
    """Whose deal a filing describes, seen from the filer whose listing ended on ``end``.

    ``buyer``: the filer acquires (an S-4 offers the filer's own shares; the text names the
    filer as the acquirer). ``target``: the filer is acquired; its own change in control (Item
    5.01) or another named acquirer with per-share terms says so. ``likely``: a closing at the
    end of the listing with per-share terms or a delisting notice (Item 3.01), which a failing
    buyer files too, and nothing that says which party files it. ``unknown``: anything else.
    ``closing``: the filing is an Item 2.01 completion."""
    terms = filing.terms
    acquirer = normal_name(str(terms.get("acquirer_name") or ""))
    named = bool(acquirer) and acquirer not in _PARTY_WORDS
    if filing.form.startswith("S-4") or (named and acquirer in own_names):
        return "buyer"
    if filing.form.startswith("8-K") and FILER_IS_ACQUIRER in filing.terms_notes.split(","):
        return "buyer"  # only there: a proxy also tells the target's own past acquisitions
    priced = terms.get("consideration") not in (None, "unknown")
    if not closing:
        return "target" if named and priced and terms.get("mentions_merger") else "unknown"
    if abs(_days(end, filing.filed)) > TARGET_CLOSE_DAYS:
        return "unknown"
    if filing.has("5.01") or (named and priced):
        return "target"
    return "likely" if priced or filing.has("3.01") else "unknown"


def item_id(security: str, kind: str, day_text: str, key: str = "") -> str:
    return "rv_" + digest([security, kind, day_text, key])[:16]


class SecurityMaster:
    """Securities as knowable at ``as_of`` (None: everything recorded)."""

    def __init__(
        self,
        lifecycles: Mapping[str, Lifecycle],
        filers: Mapping[str, Filer],
        ticker_ciks: Mapping[str, Cited],
        resolutions: Mapping[str, Resolution],
        *,
        as_of: str | None,
        policy: FinalReturnPolicy = DEFAULT_POLICY,
        identity_rule: IdentityRule = IDENTITY_RULE,
        sealed_from: str | None = None,
        edgar_before_seal: tuple[Mapping[str, Filer], Mapping[str, Cited]] | None = None,
    ):
        self.as_of = as_of
        self.sealed_from = sealed_from
        self._ids: set[str] = set()  # every id assigned, clamped-away securities included
        self.policy = policy
        self.identity_rule = identity_rule
        # vendor lifecycle entity -> its identity check (only files with a finding).
        self.identity: dict[str, dict[str, Any]] = {}
        self.scanned: int = 0
        self.filers = dict(filers)
        self.ticker_ciks = dict(ticker_ciks)
        self.resolutions = dict(resolutions)
        self.securities: dict[str, Security] = {}
        self.unmatched: list[dict[str, Any]] = []
        self._shown_filers: Mapping[str, Filer] = self.filers  # cut by a date seal (``_build``)
        # The filers and tickers as EDGAR's files said them before ``sealed_from``.
        self._edgar_before_seal = edgar_before_seal or (
            {cik: f for cik, f in self.filers.items() if self._known_before_seal(f.known_at)},
            {t: c for t, c in self.ticker_ciks.items() if self._known_before_seal(c.known_at)},
        )
        self._build(dict(lifecycles))

    @classmethod
    def from_logs(
        cls,
        *,
        vendor: DatedRowLog | None,
        edgar: DatedRowLog | None = None,
        review: DatedRowLog | None = None,
        as_of: str | None = None,
        policy: FinalReturnPolicy = DEFAULT_POLICY,
        identity_rule: IdentityRule = IDENTITY_RULE,
        sealed_from: str | None = None,
    ) -> SecurityMaster:
        lifecycles = read_lifecycles(_rows(vendor, as_of))
        filers, tickers = read_filers(_rows(edgar, as_of))
        resolutions, _ = read_resolutions(_rows(review, as_of))
        before = None
        if sealed_from is not None:
            # Read again, not filtered: a later download replaces a survivor's ticker row and
            # leaves a dead name's, so the latest rows would tell them apart.
            cut = f"{_shift(sealed_from, -1)}T23:59:59Z"
            before = read_filers(_rows(edgar, min(as_of, cut) if as_of else cut))
        return cls(
            lifecycles,
            filers,
            tickers,
            resolutions,
            as_of=as_of,
            policy=policy,
            identity_rule=identity_rule,
            sealed_from=sealed_from,
            edgar_before_seal=before,
        )

    # -- the date seal (ADR 0345) ----------------------------------------------------------

    def _unsealed(self, day_text: str) -> bool:
        return self.sealed_from is None or day_text < self.sealed_from

    def _known_before_seal(self, known_at: str) -> bool:
        return self.sealed_from is not None and "" < known_at[:10] < self.sealed_from

    def _filers_before_seal(self) -> dict[str, Filer]:
        """The filers with only the filings and span facts dated before ``sealed_from``."""
        sealed = self.sealed_from or FAR_FUTURE
        known = self._edgar_before_seal[0]
        out = {}
        for cik, filer in self.filers.items():
            # A span read before that day is a fact like any other; a later one is cut to it.
            early = known[cik].spans if cik in known else {}
            out[cik] = replace(
                filer,
                filings=[f for f in filer.filings if f.filed < sealed],
                spans=early or spans_before(filer.spans, sealed),
                spans_known_at=known[cik].spans_known_at if early else filer.spans_known_at,
            )
        return out

    def _before_seal(self, lc: Lifecycle) -> Lifecycle | None:
        """An unresolved vendor file cut to its facts dated before ``sealed_from``; None when it
        starts later. It has no EDGAR link yet. ``_clamped`` masks what its names still tell."""
        sealed = self.sealed_from or FAR_FUTURE
        start = lc.first_day or lc.start
        if start >= sealed:
            return None
        history = [(symbol, since) for symbol, since in lc.history if since < sealed]
        if lc.history and not history:
            history = [(lc.history[0][0], start)]
        anchored = lc.anchor_since
        if anchored is not None and anchored[1] >= sealed:
            anchored = (anchored[0], start)
        out = replace(
            lc,
            history=history,
            anchor_since=anchored,
            symbol=history[-1][0] if history else lc.symbol,
            cik=lc.cik if lc.vendor_cik else None,
            gaps=[g for g in lc.gaps if g["after"]["date"] < sealed],
            file_end=lc.end,
            flags=[],
            flag_days={},
        )
        if lc.status == "renamed":  # never identity-checked; ``_clamped`` reads its end
            return out
        ended = lc.end is not None and lc.end < sealed
        if not ended:
            out.status, out.delisted_at = "active", None
        if lc.last_day is not None and (not ended or lc.last_day >= sealed):
            out.last_trade = None
            out.last_day = self._last_day_before_seal(lc, ended)
        return out

    def _last_day_before_seal(self, lc: Lifecycle, ended: bool) -> str:
        """The day the identity check may take a file's rows to run to, when its last row is
        dated on or after ``sealed_from`` or can tell that the file ended there."""
        sealed = self.sealed_from or FAR_FUTURE
        last = lc.last_day or ""
        if ended:  # rows after its delisting: known only from the first of them
            first_after = ((lc.scan or {}).get("after_delisting") or {}).get("first") or {}
            if not first_after.get("date") or first_after["date"] >= sealed:
                return lc.end or last
        for gap in lc.gaps:
            if gap["before"]["date"] < sealed <= gap["after"]["date"]:
                last = gap["before"]["date"]
        if last < sealed and weekdays_between(last, sealed) > GAP_SCAN_WEEKDAYS:
            return last  # a long halt is recorded whether or not trading resumed later
        # A short halt is recorded only if nothing followed it, so it is not told apart.
        cap = _shift(sealed, -1)
        return min(cap, lc.seen[:10]) if lc.seen else cap

    def _clamped(self, lc: Lifecycle) -> Lifecycle | None:
        """A resolved lifecycle of the shown pass (cut by ``_before_seal``) as answers may show
        it. One that ended on or after ``sealed_from`` equals one that never ended."""
        sealed = self.sealed_from
        if sealed is None:
            return lc
        # Every fact is already dated before the seal; a flag's evidence can mature after it.
        flags = [f for f in lc.flags if lc.flag_days.get(f, "") < sealed]
        out = replace(
            lc,
            symbol=lc.history[-1][0] if lc.history else lc.symbol,
            scan=None,
            gaps=[],
            flags=flags,
            excluded=any(self.identity_rule.action(f) == "excluded" for f in flags),
        )
        ended = lc.end is not None and lc.end < sealed
        if not ended:
            out.status, out.delisted_at = "active", None
        if not ended or lc.file_end is None or lc.file_end >= sealed:
            # The file's name can carry its delisting date, also on a piece that ended before
            # ``sealed_from``. A file still listed is masked too: a shown name would tell it.
            out.masked_entity = f"{ENTITY}{out.symbol}"
            if out.first_trade is not None:
                out.first_trade = replace(out.first_trade, cite="")
            if out.last_trade is not None:
                out.last_trade = replace(out.last_trade, cite="")
            if ":symbols.csv#" not in out.cite:
                out.cite = ""
        if not ended or out.last_trade is None or (lc.last_day or "") >= sealed:
            out.last_trade, out.last_day = None, None
        return out

    # -- identity --------------------------------------------------------------------------

    @staticmethod
    def _link_cik(
        lc: Lifecycle, filers: Mapping[str, Filer], ticker_ciks: Mapping[str, Cited]
    ) -> None:
        if lc.cik is not None:
            return
        mapped = ticker_ciks.get(lc.symbol.upper())
        if mapped is not None and lc.status == "active":
            lc.cik = replace(mapped, confidence="low" if lc.provisional else "high")
            return
        holders = [f for f in filers.values() if lc.symbol.upper() in f.tickers]
        # EDGAR's tickers are today's. For a listing that is over, today's holder may be another
        # company on a recycled symbol, unless it was already filing while the listing lived.
        if len(holders) == 1 and (lc.status == "active" or _filed_during(holders[0], lc)):
            lc.cik = Cited(
                holders[0].cik,
                holders[0].known_at,
                f"sec:submissions/CIK{holders[0].cik}.json",
                "low" if lc.provisional else "medium",
            )

    def _build(self, lifecycles: dict[str, Lifecycle]) -> None:
        shown = None  # the same files cut to before the date seal, not yet linked
        if self.sealed_from is not None:
            cut = {key: self._before_seal(lc) for key, lc in lifecycles.items()}
            shown = {key: lc for key, lc in cut.items() if lc is not None}
        for lc in lifecycles.values():
            self._link_cik(lc, self.filers, self.ticker_ciks)
        starts: dict[tuple[str, str], tuple[str, str]] = {}
        for chain, flags in self._grouped(lifecycles, self.filers):
            sid, anchor = starts[self._start_key(chain)] = self._assign_id(chain)
            if shown is None:
                self._security(sid, anchor, chain, flags)
        if shown is not None:
            # Every id is fixed above; what is shown rests on facts dated before the seal only.
            recorded = self.identity, self.scanned
            for lc in shown.values():
                self._link_cik(lc, *self._edgar_before_seal)
            self._shown_filers = self._filers_before_seal()
            for chain, flags in self._grouped(shown, self._shown_filers):
                sid, anchor = starts.get(self._start_key(chain)) or self._assign_id(chain)
                self._security(sid, anchor, chain, flags)
            self.identity, self.scanned = recorded
            # The build order tells who had a link.
            self.securities = dict(sorted(self.securities.items()))
            self.unmatched.sort(key=lambda row: (row["end"], row["security_id"]))
        self._acquirers()
        self._apply_resolutions()

    @staticmethod
    def _start_key(chain: list[Lifecycle]) -> tuple[str, str]:
        """Where a chain starts: its first vendor file, whole or split, and the day in it."""
        first = chain[0]
        return first.source_entity, first.first_day or first.start

    def _assign_id(self, chain: list[Lifecycle]) -> tuple[str, str]:
        anchor = chain[0].anchor
        sid = security_id(anchor)
        if sid in self._ids:  # two lifecycles with one anchor: never silently merged
            sid = security_id(anchor + "|" + chain[0].entity)
        self._ids.add(sid)
        return sid, anchor

    def _grouped(
        self, lifecycles: dict[str, Lifecycle], filers: Mapping[str, Filer]
    ) -> list[tuple[list[Lifecycle], list[str]]]:
        """The lifecycles, split by the identity check, as the chains that are securities."""
        renamed = {k: lc for k, lc in lifecycles.items() if lc.status == "renamed"}
        primary = {k: lc for k, lc in lifecycles.items() if lc.status != "renamed"}
        orphan_renamed: list[Lifecycle] = []
        for lc in renamed.values():
            ident = lc.entity.rsplit("@renamed:", 1)[-1]
            match = [
                other
                for other in primary.values()
                if (other.figi == ident or (other.cik and other.cik.value == ident.zfill(10)))
                and any(sym == lc.symbol for sym, _ in other.history)
            ]
            if len(match) != 1:
                orphan_renamed.append(lc)
        pieces: list[Lifecycle] = []
        for key in sorted(primary):
            pieces += self._identity(primary[key], primary, filers)
        return self._chains(pieces) + [([lc], ["renamed_unlinked"]) for lc in orphan_renamed]

    def _chains(self, lifecycles: list[Lifecycle]) -> list[tuple[list[Lifecycle], list[str]]]:
        """Chain lifecycles of one CIK that end and restart within LINK_GAP_DAYS."""
        by_cik: dict[str, list[Lifecycle]] = defaultdict(list)
        loose: list[Lifecycle] = []
        for lc in lifecycles:
            (by_cik[lc.cik.value] if lc.cik else loose).append(lc)
        chains: list[tuple[list[Lifecycle], list[str]]] = [([lc], []) for lc in loose]
        for group in by_cik.values():
            group.sort(key=lambda lc: (lc.first_day or lc.start, lc.entity))
            current: list[Lifecycle] = [group[0]]
            for lc in group[1:]:
                prev = current[-1]
                end = prev.end
                begin = lc.first_day or lc.start
                if end is not None and 0 < _days(end, begin) <= LINK_GAP_DAYS:
                    current.append(lc)
                else:
                    chains.append((current, []))
                    current = [lc]
            chains.append((current, []))
        return chains

    # -- the vendor identity check (identity.py, review B1) -----------------------------------

    def _finding(self, code: str, scope: Any, **detail: Any) -> dict[str, Any]:
        return {"code": code, "action": self.identity_rule.action(code), "_scope": scope, **detail}

    def _evidence_day(self, finding: Mapping[str, Any]) -> str:
        """The day a finding's evidence is first visible; "" when it carries none."""
        if finding.get("gap"):
            return finding["gap"]["after"]["date"]
        if finding["code"] == "rows_after_delisting":
            return (finding.get("first_after") or {}).get("date") or finding["last_trade_date"]
        if finding.get("terminal_filed"):
            slack = self.identity_rule.edgar_terminal_slack_days
            return shift(finding["terminal_filed"], slack)
        return finding.get("first_filed") or ""

    def _filer_facts(
        self, lc: Lifecycle, filers: Mapping[str, Filer]
    ) -> tuple[Filer | None, FilerSpan | None, Filing | None]:
        """The filer of a lifecycle's CIK, its filing span and its terminal filing."""
        filer = filers.get(lc.cik.value) if lc.cik else None
        span = filer_span(filer.spans) if filer else None
        terminal = terminal_filing(filer.filings, span, self.identity_rule) if filer else None
        return filer, span, terminal

    def _identity(
        self, lc: Lifecycle, everyone: Mapping[str, Lifecycle], filers: Mapping[str, Filer]
    ) -> list[Lifecycle]:
        """Split, flag or exclude one vendor lifecycle under the identity rule.

        Returns the lifecycle itself, or its pieces when a long gap carries identity
        evidence. A piece on the side the evidence excludes keeps no CIK, FIGI, name, type
        or exchange (they are the file's last-known identity, which belongs to the other
        side), so it never chains to the issuer and ends as its own terminal security.
        """
        rule = self.identity_rule
        if lc.scan is not None:
            self.scanned += 1
        filer, span, terminal = self._filer_facts(lc, filers)
        findings: list[dict[str, Any]] = []
        if lc.first_trade is not None and lc.scan is None:
            findings.append(
                self._finding("identity_unscanned", "all", detail="edges_index_without_scan")
            )
        if lc.delisted_at and lc.last_day:
            if lc.last_day > shift(lc.delisted_at, rule.rows_after_delisting_days):
                after = (lc.scan or {}).get("after_delisting") or {}
                findings.append(
                    self._finding(
                        "rows_after_delisting",
                        "last",
                        detail="priced_rows_after_vendor_delisted_at",
                        vendor_delisted_at=lc.delisted_at,
                        last_trade_date=lc.last_day,
                        rows_after=after.get("rows"),
                        first_after=_without_price(after.get("first")),
                    )
                )
        splits: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
        for gap in lc.gaps:
            if gap["weekdays"] <= rule.gap_trading_days:
                continue
            before, after = gap["before"], gap["after"]
            jump = log_return(before["close"], after["close"])
            evidence = self._gap_evidence(lc, gap, span, terminal, everyone)
            sides = sorted({e["side"] for e in evidence})
            row = {
                "before": _without_price(before),
                "after": _without_price(after),
                "calendar_days": gap["calendar_days"],
                "weekdays": gap["weekdays"],
                "log_return": None if jump is None else round(jump, 6),
                "cite": gap["cite"],
                "evidence": evidence,
            }
            days = ("days", before["date"], after["date"])
            if len(sides) == 1:
                splits.append((gap, sides[0], row))
            else:
                why = "conflicting_identity_evidence" if sides else "no_identity_evidence"
                findings.append(self._finding("identity_gap", days, detail=why, gap=row))
            if jump is not None and abs(jump) > rule.max_abs_log_jump:
                findings.append(
                    self._finding(
                        "price_jump_across_gap", days, detail="abs_log_return_above_rule", gap=row
                    )
                )
        pieces = self._split(lc, splits) if splits else [lc]
        if pieces is None:  # the evidence excludes every piece: it cannot be right
            for gap, _, row in splits:
                days = ("days", gap["before"]["date"], gap["after"]["date"])
                findings.append(
                    self._finding(
                        "identity_gap", days, detail="evidence_excludes_every_piece", gap=row
                    )
                )
            pieces, splits = [lc], []
        for gap, side, row in splits:
            days = ("days", gap["before"]["date"], gap["after"]["date"])
            findings.append(
                self._finding(
                    "identity_split",
                    days,
                    detail=f"identity_evidence_excludes_{side}_side",
                    excluded_side=side,
                    gap=row,
                )
            )
        for piece in pieces:
            findings += self._piece_checks(piece, filer, span, terminal)
        if not findings:
            return pieces
        for found in findings:
            scope = found.pop("_scope")
            touched = [p for p in pieces if _touches(p, scope, pieces)]
            found["pieces"] = [p.entity for p in touched]
            for p in touched:
                if found["code"] not in p.flags:
                    p.flags.append(found["code"])
                seen_on = self._evidence_day(found)
                p.flag_days[found["code"]] = min(p.flag_days.get(found["code"], seen_on), seen_on)
                if found["action"] == "excluded":
                    p.excluded = True
        scan = lc.scan or {}
        self.identity[lc.entity] = {
            "lifecycle": lc.entity,
            "file": scan.get("file") or (lc.first_trade.cite if lc.first_trade else ""),
            "symbol": lc.symbol,
            "vendor_name": lc.name,
            "vendor_type": lc.type,
            "vendor_status": lc.status,
            "vendor_delisted_at": lc.delisted_at,
            "cik": lc.cik.value if lc.cik else None,
            "first_trade_date": lc.first_day,
            "last_trade_date": lc.last_day,
            "rows": scan.get("rows"),
            "largest_gap": _gap_without_prices(scan.get("largest_gap")),
            "findings": findings,
            "pieces": [
                {
                    "entity": p.entity,
                    "first_trade_date": p.first_day,
                    "last_trade_date": p.last_day,
                    "holds_vendor_identity": p.cik is not None or bool(p.name),
                }
                for p in pieces
            ],
        }
        return pieces

    def _gap_evidence(
        self,
        lc: Lifecycle,
        gap: dict[str, Any],
        span: FilerSpan | None,
        terminal: Filing | None,
        everyone: Mapping[str, Lifecycle],
    ) -> list[dict[str, Any]]:
        """Security-level evidence that the two sides of a gap are different securities.
        Each item names the side that is *not* the file's last-known identity."""
        rule = self.identity_rule
        before, after = gap["before"]["date"], gap["after"]["date"]
        cik = lc.cik.value if lc.cik else None
        out: list[dict[str, Any]] = []
        if (
            "edgar_first_filing_after_gap" in rule.split_evidence
            and span is not None
            and span.first_filed
        ):
            cutoff = shift(span.first_filed, -rule.edgar_start_slack_days)
            if before < cutoff <= after:
                out.append(
                    {
                        "kind": "edgar_first_filing_after_gap",
                        "side": "before",
                        "cik": cik,
                        "first_filed": span.first_filed,
                        "cite": f"sec:submissions/CIK{cik}.json",
                    }
                )
        if "edgar_terminal_before_gap" in rule.split_evidence and terminal is not None:
            limit = shift(terminal.filed, rule.edgar_terminal_slack_days)
            if before <= limit < after:
                out.append(
                    {
                        "kind": "edgar_terminal_before_gap",
                        "side": "after",
                        "cik": cik,
                        "terminal_form": terminal.form,
                        "terminal_filed": terminal.filed,
                        "cite": terminal.cite,
                    }
                )
        if "other_lifecycle_claims_side" in rule.split_evidence:
            sides = (("before", lc.first_day or before, before), ("after", after, lc.last_day))
            for key in sorted(everyone):
                other = everyone[key]
                if other is lc:
                    continue
                differs = _identity_differs(lc, other)
                if not differs:
                    continue  # the same symbol alone is never evidence
                for side, low, high in sides:
                    high = high or low
                    held = _symbol_on(lc, high if side == "before" else low).upper()
                    for symbol, start, end in _intervals(other):
                        if symbol.upper() == held and start <= high and (end is None or end >= low):
                            out.append(
                                {
                                    "kind": "other_lifecycle_claims_side",
                                    "side": side,
                                    "lifecycle": other.entity,
                                    "symbol": symbol,
                                    "interval": [start, end],
                                    "differs_by": differs,
                                }
                            )
                            break
        return out

    def _split(
        self, lc: Lifecycle, splits: list[tuple[dict[str, Any], str, dict[str, Any]]]
    ) -> list[Lifecycle] | None:
        """Cut a lifecycle at the split gaps. None when no piece could keep the identity."""
        base = (lc.first_trade.cite if lc.first_trade else "").split("#L")[0]

        def point(raw: dict[str, Any], known_at: str) -> tuple[str, Cited]:
            return raw["date"], Cited(float(raw["close"]), known_at, f"{base}#L{raw['line']}")

        # ``last_trade`` is None when a date seal hides it.
        assert lc.first_trade is not None
        assert lc.first_day is not None and lc.last_day is not None
        ordered = sorted(splits, key=lambda item: item[0]["before"]["date"])
        edges: list[tuple[tuple[str, Cited], tuple[str, Cited | None]]] = []
        start = (lc.first_day, lc.first_trade)
        for gap, _, _ in ordered:
            edges.append((start, point(gap["before"], gap["known_at"])))
            start = point(gap["after"], gap["known_at"])
        edges.append((start, (lc.last_day, lc.last_trade)))

        def orphan(first: str, last: str) -> bool:  # evidence excludes this span
            return any(
                (side == "before" and last <= gap["before"]["date"])
                or (side == "after" and first >= gap["after"]["date"])
                for gap, side, _ in ordered
            )

        if all(orphan(first[0], last[0]) for first, last in edges):
            return None
        pieces = []
        for index, ((first_day, first), (last_day, last)) in enumerate(edges):
            final = index == len(edges) - 1
            anchored = lc.anchor_since if index == 0 else None
            if anchored is not None and anchored[1] > last_day:
                anchored = (anchored[0], first_day)
            piece = replace(
                lc,
                entity=f"{lc.entity}#seg:{first_day}",
                first_trade=first,
                first_day=first_day,
                last_trade=last,
                last_day=last_day,
                history=_slice_history(lc.history, first_day, last_day, index == 0),
                anchor_since=anchored,
                gaps=[g for g in lc.gaps if first_day <= g["before"]["date"] < last_day],
                vendor_entity=lc.entity,
                segment=(first_day, last_day),
                flags=[],
                flag_days={},
                excluded=False,
            )
            if not final:
                piece.status, piece.delisted_at = "split", None
            if orphan(first_day, last_day):
                piece.cik, piece.figi, piece.name, piece.type, piece.exchange = (
                    None,
                    "",
                    "",
                    "",
                    "",
                )
            pieces.append(piece)
        return pieces

    def _piece_checks(
        self,
        piece: Lifecycle,
        filer: Filer | None,
        span: FilerSpan | None,
        terminal: Filing | None,
    ) -> list[dict[str, Any]]:
        """EDGAR span and vendor-type checks on a piece that holds the file's identity."""
        rule = self.identity_rule
        scope = ("piece", piece.entity)
        out = []
        if piece.cik is not None and span is not None:
            if span.first_filed and piece.first_day:
                if piece.first_day < shift(span.first_filed, -rule.edgar_start_slack_days):
                    out.append(
                        self._finding(
                            "edgar_span_conflict",
                            scope,
                            detail="priced_span_starts_before_first_filing",
                            cik=piece.cik.value,
                            first_filed=span.first_filed,
                            first_trade_date=piece.first_day,
                        )
                    )
        if piece.cik is not None and terminal is not None and piece.last_day:
            if piece.last_day > shift(terminal.filed, rule.edgar_terminal_slack_days):
                out.append(
                    self._finding(
                        "edgar_span_conflict",
                        scope,
                        detail="priced_span_continues_after_terminal_filing",
                        cik=piece.cik.value,
                        terminal_form=terminal.form,
                        terminal_filed=terminal.filed,
                        terminal_cite=terminal.cite,
                        last_trade_date=piece.last_day,
                    )
                )
        vtype = piece.type.upper()
        if vtype:
            edgar_name = filer.name if (filer and piece.cik) else ""
            edgar_fund = bool(piece.cik) and (
                fund_like_name(edgar_name) or (span is not None and span.fund_forms > 0)
            )
            edgar_operating = (
                bool(piece.cik)
                and span is not None
                and span.operating
                and not fund_like_name(edgar_name)
            )
            detail = None
            if vtype in rule.fund_types and edgar_operating:
                detail = "vendor_type_fund_but_edgar_operating_issuer"
            elif vtype == "CS" and (fund_like_name(piece.name) or edgar_fund):
                detail = "vendor_type_cs_but_fund_evidence"
            if detail is not None:
                out.append(
                    self._finding(
                        "vendor_type_conflict",
                        scope,
                        detail=detail,
                        vendor_type=piece.type,
                        vendor_name=piece.name,
                        edgar_name=edgar_name or None,
                        edgar_periodic_forms=None if span is None else span.periodic_forms,
                        edgar_fund_forms=None if span is None else span.fund_forms,
                    )
                )
        return out

    def _security(self, sid: str, anchor: str, chain: list[Lifecycle], flags: list[str]) -> None:
        if sid != security_id(anchor):
            flags = [*flags, "anchor_collision"]
        # The id is fixed already, so a sealed window never moves one.
        chain = [c for lc in chain if (c := self._clamped(lc)) is not None]
        if not chain:
            return
        for lc in chain:
            flags = [*flags, *(f for f in lc.flags if f not in flags)]
        if any(lc.price_unindexed for lc in chain) and "price_entity_unindexed" not in flags:
            # Not an identity finding: the stored identity report and its guard are unchanged.
            flags = [*flags, "price_entity_unindexed"]
        if any(lc.provisional for lc in chain):
            # Like the flag above: a review item, not a finding of the identity rule.
            flags = [*flags, "symbols_missing"]
        security = Security(sid, anchor, chain, flags=list(flags))
        security.excluded = any(lc.excluded for lc in chain)
        ciks = [lc.cik for lc in chain if lc.cik is not None]
        security.cik = ciks[-1] if ciks else None
        self._tickers(security)
        self._events(security)
        self.securities[sid] = security

    def _tickers(self, security: Security) -> None:
        for index, lc in enumerate(security.lifecycles):
            history = lc.history or [(lc.symbol, lc.first_day or lc.start)]
            for i, (symbol, since) in enumerate(history):
                if i + 1 < len(history):
                    end: str | None = _shift(history[i + 1][1], -1)
                elif index + 1 < len(security.lifecycles):
                    end = lc.end
                else:
                    end = lc.end
                start = max(since, lc.first_day) if (i == 0 and lc.first_day) else since
                security.tickers.append(
                    TickerInterval(
                        symbol,
                        start,
                        end,
                        lc.known_at,
                        lc.cite or lc.public_entity,
                        _weakest((lc.confidence, "high" if lc.history else "medium")),
                    )
                )

    # -- events ------------------------------------------------------------------------------

    def _event(
        self,
        security: Security,
        kind: str,
        day_text: str,
        details,
        known_at,
        cites,
        confidence="high",
        needs_review=False,
        notes=(),
        key="",
    ) -> Event:
        event = Event(
            kind,
            day_text,
            dict(details),
            known_at,
            tuple(c for c in cites if c),
            confidence,
            needs_review,
            item_id(security.security_id, kind, day_text, key),
            tuple(notes),
        )
        security.events.append(event)
        return event

    def _events(self, security: Security) -> None:
        first = security.first
        self._event(
            security,
            "listing",
            security.start,
            {
                "exchange": first.exchange,
                "exchange_basis": "vendor_last_known",
                "symbol": security.tickers[0].symbol if security.tickers else first.symbol,
            },
            first.known_at,
            [first.cite, first.first_trade.cite if first.first_trade else ""],
            confidence=first.confidence,
        )
        for lc in security.lifecycles:
            for (old, _), (new, since) in zip(lc.history, lc.history[1:], strict=False):
                self._event(
                    security,
                    "ticker_change",
                    since,
                    {"from": old, "to": new},
                    lc.known_at,
                    [lc.cite],
                    confidence=lc.confidence,
                    key=f"{old}>{new}",
                )
        for prev, nxt in zip(security.lifecycles, security.lifecycles[1:], strict=False):
            kind = "exchange_move" if prev.exchange != nxt.exchange else "ticker_change"
            details = {
                "from": prev.history[-1][0] if prev.history else prev.symbol,
                "to": nxt.history[0][0] if nxt.history else nxt.symbol,
                "from_exchange": prev.exchange,
                "to_exchange": nxt.exchange,
                "basis": "cik_continuity",
            }
            self._event(
                security,
                kind,
                nxt.first_day or nxt.start,
                details,
                later(prev.known_at, nxt.known_at),
                [prev.cite, nxt.cite, "cik-continuity"],
                confidence="medium",
            )
        filer = self.filers.get(security.cik.value) if security.cik else None
        filings = [f for f in filer.filings if self._unsealed(f.filed)] if filer else []
        start, end = security.start, security.end
        horizon = _shift(end, self.policy.match_days_after) if end else None
        for filing in filings:
            if filing.filed < _shift(start, -MERGER_LOOKBACK_DAYS):
                continue
            if horizon is not None and filing.filed > horizon:
                continue
            if filing.form.startswith("15"):
                self._event(
                    security,
                    "deregistration",
                    filing.filed,
                    {"form": filing.form},
                    filing.known_at,
                    [filing.cite],
                    key=filing.accession,
                )
            if filing.has("1.03"):
                self._event(
                    security,
                    "bankruptcy",
                    filing.filed,
                    {"form": filing.form},
                    filing.known_at,
                    [filing.cite],
                    key=filing.accession,
                )
            if filing.has("3.01"):
                self._event(
                    security,
                    "delisting_notice",
                    filing.filed,
                    {"form": filing.form},
                    filing.known_at,
                    [filing.cite],
                    key=filing.accession,
                )
            spin = filing.terms.get("spinoff_ratio") if filing.terms else None
            if filing.form.startswith("10-12") or (
                spin is not None and filing.terms.get("mentions_spinoff")
            ):
                role = "child" if filing.form.startswith("10-12") else "parent"
                confident = spin is not None and filing.terms_confidence == "high"
                self._event(
                    security,
                    "spinoff",
                    filing.filed,
                    {"role": role, "distribution_ratio": spin, "form": filing.form},
                    later(filing.known_at, filing.terms_known_at),
                    [filing.cite],
                    confidence="high" if confident else "low",
                    needs_review=not confident,
                    notes=() if confident else ("spinoff_terms_unparsed",),
                    key=filing.accession,
                )
        if end is not None:
            self._terminal(security, filings)

    def _terminal(self, security: Security, filings: list[Filing]) -> None:
        last = security.last
        end = security.end or ""
        window = [
            f
            for f in filings
            if _shift(end, -self.policy.match_days_before)
            <= f.filed
            <= _shift(end, self.policy.match_days_after)
        ]

        def completion(f: Filing) -> bool:  # a spin-off completion is not an acquisition
            return f.has("2.01") and not (
                f.terms.get("mentions_spinoff")
                and not f.terms.get("mentions_merger")
                and f.terms.get("consideration") in (None, "unknown")
            )

        has = {
            "2.01": [f for f in window if completion(f)],
            "1.03": [f for f in window if f.has("1.03")],
            "3.01": [f for f in window if f.has("3.01")],
            "25": [f for f in window if f.form == "25"],
            "25-NSE": [f for f in window if f.form == "25-NSE"],
            "15": [f for f in window if f.form.startswith("15")],
        }
        deal_docs = [
            f
            for f in filings
            if f.form in ("DEFM14A", "DEFM14C", "S-4", "S-4/A", "SC TO-T") or f.has("1.01")
            if _shift(end, -MERGER_LOOKBACK_DAYS) <= f.filed <= _shift(end, 31)
        ]
        bankrupt_text = any(f.terms.get("mentions_bankruptcy") for f in window if f.terms)
        voluntary_text = any(f.terms.get("mentions_voluntary_delisting") for f in window if f.terms)
        # Whose deal each document describes: the filer's own purchases explain no ending.
        filer = self._shown_filers.get(security.cik.value) if security.cik else None
        vendor_names = {normal_name(lc.name) for lc in security.lifecycles} - {""}
        own_names = set(vendor_names)
        if filer is not None:
            own = [filer.name, *(n for n, day_ in filer.former_names if self._unsealed(day_))]
            own_names |= {normal_name(name) for name in own} - {""}
        sides = {
            f.accession: _deal_side(f, own_names, end, closing=f in has["2.01"])
            for f in deal_docs + has["2.01"]
        }
        # A filer name from EDGAR that made a document the buyer's is an input of the answer.
        names_known = None
        if filer is not None and any(
            sides[f.accession] == "buyer"
            and normal_name(str(f.terms.get("acquirer_name") or "")) in own_names - vendor_names
            for f in deal_docs + has["2.01"]
        ):
            names_known = filer.names_known_at
        closed = [f for f in has["2.01"] if sides[f.accession] == "target"]
        likely = [f for f in has["2.01"] if sides[f.accession] == "likely"]
        merger_docs = [f for f in deal_docs if f not in has["2.01"]]
        merger_docs = [f for f in merger_docs if f.terms.get("mentions_merger")]
        agreed = [f for f in merger_docs if sides[f.accession] == "target"]
        open_docs = [f for f in merger_docs if sides[f.accession] != "buyer"]
        # A change in control of the filer as its listing ends, with a merger on file.
        control = [
            f
            for f in window
            if f.has("5.01")
            and abs(_days(end, f.filed)) <= TARGET_CLOSE_DAYS
            and sides.get(f.accession) != "buyer"
        ]
        control = control if open_docs else []
        considered: list[Filing] = []  # deal documents that decided against ``acquired``
        notes: list[str] = []
        evidence: list[Filing] = []
        needs_review = False
        if security.cik is None:
            reason, confidence = "unknown", "low"
            needs_review = True
            notes.append("no_cik")
        elif (has["1.03"] or bankrupt_text) and has["2.01"]:
            reason, confidence = "bankruptcy_or_for_cause", "low"
            needs_review = True
            evidence = has["1.03"] + has["2.01"]
            notes.append("bankruptcy_and_acquisition_both_filed")
        elif has["1.03"] or bankrupt_text:
            reason, confidence = "bankruptcy_or_for_cause", "high" if has["1.03"] else "medium"
            evidence = has["1.03"] or [f for f in window if f.terms.get("mentions_bankruptcy")]
        elif closed or control or likely or agreed:
            reason = "acquired"
            # An Item 3.01 in a closing 8-K (or its amendment) is not a second source for it.
            notices = [f for f in has["3.01"] if not f.has("2.01")]
            corroborated = bool(has["25-NSE"] or has["25"] or has["15"] or notices)
            confidence = "high" if closed and corroborated else "medium"
            evidence = (closed or control or likely or agreed) + has["25-NSE"] + has["25"]
            if not closed and not control:
                needs_review = True
                # Likely: only the timing says so. Agreed: the deal may not have closed.
                notes.append("target_side_unconfirmed" if likely else "deal_completion_not_filed")
        elif has["25"] and not has["25-NSE"]:
            reason, confidence = "voluntary", "medium"
            evidence = has["25"]
        elif voluntary_text:
            reason, confidence = "voluntary", "medium"
            evidence = [f for f in window if f.terms.get("mentions_voluntary_delisting")]
        elif has["3.01"] or has["25-NSE"]:
            reason, confidence = "bankruptcy_or_for_cause", "low"
            needs_review = True
            evidence = has["3.01"] + has["25-NSE"]
            notes.append("exchange_removal_without_explanation")
        elif has["15"]:
            reason, confidence = "voluntary", "low"
            needs_review = True
            evidence = has["15"]
            notes.append("deregistration_only")
        else:
            reason, confidence = "unknown", "low"
            needs_review = True
            notes.append("no_explaining_filing_in_window")
        span_known = None
        explained = reason == "acquired" or bool(has["1.03"]) or bankrupt_text
        if security.cik is not None and not explained:
            undecided = [f for f in has["2.01"] if sides[f.accession] != "buyer"] + open_docs
            if undecided:
                needs_review = True
                considered = undecided
                notes.append("deal_without_target_evidence")
            elif has["2.01"] or merger_docs:
                considered = has["2.01"] + merger_docs
                notes.append("filer_was_the_acquirer")
                # The buyer reading can be wrong (a new holding company, a reverse merger, a
                # merger of equals), and these are the documents a target's ending also has.
                if any(
                    f.form.startswith("S-4")
                    or (f.has("2.01") and abs(_days(end, f.filed)) <= TARGET_CLOSE_DAYS)
                    for f in considered
                ):
                    needs_review = True
            span = filer_span(filer.spans) if filer else None
            reported = span.last_periodic if span else None
            if (has["25"] or has["25-NSE"]) and filer is not None and reported is not None:
                span_known = filer.spans_known_at  # also when it shows no later report
                if terminal_filing(window, span, self.identity_rule) is None:
                    # It went on reporting. A Form 15 since then, however late, says it went
                    # dark; without one, another class was removed or the listing moved.
                    dark = [f for f in filings if f.form.startswith("15") and f.filed >= reported]
                    if dark:
                        considered = [*considered, dark[0]]
                    else:
                        confidence, needs_review = "low", True
                        notes.append("possible_exchange_move")
        if last.provisional:  # the ending is read from a file name; an owner confirms it
            confidence, needs_review = "low", True
            notes.append("symbols_missing")
        details: dict[str, Any] = {
            "reason": reason,
            "last_trade_date": last.last_day,
            "last_close": None if last.last_trade is None else last.last_trade.value,
            "vendor_delisted_at": last.delisted_at,
            "exchange": last.exchange,
        }
        used = evidence + considered
        known_at = later(later(last.known_at, span_known), names_known)
        for f in used:
            known_at = later(later(known_at, f.known_at), f.terms_known_at)
        cites = [last.cite, last.last_trade.cite if last.last_trade else ""] + [
            f.cite for f in used
        ]
        if reason == "acquired":
            terms, terms_known, terms_cites, terms_notes, terms_ok = self._terms(
                has["2.01"] + deal_docs, sides
            )
            details |= terms
            known_at = later(known_at, terms_known)
            cites += terms_cites
            notes += terms_notes
            last_close, cash = details["last_close"], terms.get("cash_per_share")
            if (
                terms_ok
                and terms["consideration"] == "cash"
                and isinstance(cash, int | float)
                and isinstance(last_close, int | float)
                and last_close > 0
                and implausible_deal_return(cash / last_close - 1.0)
            ):
                terms_ok, terms_notes = False, [*terms_notes, DEAL_RETURN_IMPLAUSIBLE]
            self._event(
                security,
                "merger",
                end,
                dict(terms) | {"target": security.security_id},
                later(known_at, terms_known) or known_at,
                cites[2:] or cites,
                confidence="high" if terms_ok and not last.provisional else "low",
                needs_review=not terms_ok or last.provisional is not None,
                notes=terms_notes,
            )
        if not security.cik:
            self.unmatched.append(
                {
                    "security_id": security.security_id,
                    "symbol": security.tickers[-1].symbol if security.tickers else last.symbol,
                    "end": end,
                    "why": "no_cik",
                }
            )
        elif not evidence:
            self.unmatched.append(
                {
                    "security_id": security.security_id,
                    "symbol": security.tickers[-1].symbol if security.tickers else last.symbol,
                    "end": end,
                    "why": "no_explaining_filing_in_window",
                }
            )
        self._event(
            security,
            "delisting",
            end,
            details,
            known_at or last.known_at,
            cites,
            confidence=confidence,
            needs_review=needs_review,
            notes=notes,
        )

    def _terms(self, filings: list[Filing], sides: Mapping[str, str]):
        """Deal terms from the parsed documents. Agreeing high-confidence parses only, and one
        of them must be about the filer being acquired: what the filer itself paid for another
        company is never read."""
        parsed = [
            f
            for f in filings
            if f.terms
            and f.terms.get("consideration") != "unknown"
            and sides[f.accession] != "buyer"
        ]
        if not parsed:
            return ({"consideration": "unknown"}, None, [], ["merger_terms_not_found"], False)
        keys = ("consideration", "cash_per_share", "exchange_ratio")
        variants = {tuple(f.terms.get(k) for k in keys) for f in parsed}
        best = parsed[-1]
        terms = {k: best.terms.get(k) for k in keys}
        terms["acquirer_name"] = next(
            (f.terms["acquirer_name"] for f in reversed(parsed) if f.terms.get("acquirer_name")),
            None,
        )
        notes: list[str] = []
        ok = all(f.terms_confidence == "high" for f in parsed) and len(variants) == 1
        if len(variants) > 1:
            notes.append("filings_disagree_on_terms")
        if not ok and not notes:
            notes.append("merger_terms_low_confidence")
        # A merger proxy is the filer's own, and the caller knows the filer was acquired.
        if all(
            sides[f.accession] == "unknown" and f.form not in ("DEFM14A", "DEFM14C") for f in parsed
        ):
            ok = False
            notes.append("merger_terms_not_from_the_target")
        known = max((f.terms_known_at or f.known_at for f in parsed), default=None)
        return terms, known, [f.cite for f in parsed], notes, ok

    def _acquirers(self) -> None:
        """Name-match an acquirer to a security listed on the deal date (medium)."""
        names: dict[str, list[Security]] = defaultdict(list)
        for security in self.securities.values():
            candidates = {security.name}
            if security.cik and security.cik.value in self.filers:
                candidates.add(self.filers[security.cik.value].name)
            for candidate in candidates:
                if candidate:
                    names[normal_name(candidate)].append(security)
        for security in self.securities.values():
            for event in security.events:
                if event.kind != "merger":
                    continue
                name = event.details.get("acquirer_name")
                if not name:
                    if event.details.get("consideration") in ("stock", "mixed"):
                        event.needs_review = True
                        event.notes = (*event.notes, "acquirer_unresolved")
                    continue
                matches = list(
                    {
                        s.security_id: s
                        for s in names.get(normal_name(name), [])
                        if s.security_id != security.security_id and s.listed_on(event.day)
                    }.values()
                )
                if len(matches) == 1:
                    event.details["acquirer_security"] = matches[0].security_id
                    event.details["acquirer_match"] = "name_medium"
                    if security.terminal is not None:
                        security.terminal.details["acquirer_security"] = matches[0].security_id
                elif event.details.get("consideration") in ("stock", "mixed"):
                    event.needs_review = True
                    event.notes = (*event.notes, "acquirer_unresolved")

    def _apply_resolutions(self) -> None:
        for security in self.securities.values():
            for event in security.events:
                resolution = self.resolutions.get(event.item_id)
                if resolution is None:
                    continue
                event.details |= resolution.values
                event.known_at = later(event.known_at, resolution.known_at) or event.known_at
                event.cites = (*event.cites, resolution.cite)
                event.confidence = "owner"
                event.needs_review = False
                event.notes = (*event.notes, "owner_resolved")
                if event.kind == "merger":
                    terminal = security.terminal
                    if terminal is not None:
                        for key in (
                            "consideration",
                            "cash_per_share",
                            "exchange_ratio",
                            "acquirer_security",
                        ):
                            if key in resolution.values:
                                terminal.details[key] = resolution.values[key]

    # -- queries -----------------------------------------------------------------------------

    def get(self, sid: str) -> Security:
        try:
            return self.securities[sid]
        except KeyError:
            raise KeyError(f"no security {sid} as of {self.as_of or 'now'}") from None

    def universe(self, on: str) -> list[Security]:
        """Listed on ``on``. A security the identity rule excludes is never a member."""
        return sorted(
            (s for s in self.securities.values() if s.listed_on(on) and not s.excluded),
            key=lambda s: (s.ticker_on(on) or "", s.security_id),
        )

    def security_types(self) -> dict[str, str]:
        """Price entity to the vendor's type label, for a universe's security-type filter.

        The label is the vendor's last known one, not dated. It is empty, which a filter reads as
        unknown, when the vendor gives none, when the identity rule flagged it
        (``vendor_type_conflict``), and when securities that share a price file disagree."""
        found: dict[str, set[str]] = {}
        for security in self.securities.values():
            for lc in security.lifecycles:
                label = "" if "vendor_type_conflict" in lc.flags else lc.type
                for entity in lc.price_entities:
                    found.setdefault(entity, set()).add(label)
        return {e: min(seen) if len(seen) == 1 else "" for e, seen in sorted(found.items())}

    def resolve(self, ticker: str, on: str) -> list[Security]:
        ticker = ticker.upper()
        return [
            s
            for s in self.securities.values()
            if not s.excluded and (s.ticker_on(on) or "").upper() == ticker
        ]

    def review_queue(self) -> list[dict[str, Any]]:
        out = []
        for security in self.securities.values():
            for event in security.events:
                if event.needs_review:
                    out.append(
                        {
                            "item_id": event.item_id,
                            "security_id": security.security_id,
                            "symbol": security.tickers[-1].symbol
                            if security.tickers
                            else security.last.symbol,
                            **event.to_json(),
                        }
                    )
            for flag in security.flags:
                out.append(
                    {
                        "item_id": item_id(security.security_id, flag, security.start),
                        "security_id": security.security_id,
                        "kind": flag,
                        "date": security.start,
                        "needs_review": True,
                        "notes": [flag],
                    }
                )
        return sorted(out, key=lambda item: (item["date"], item["item_id"]))

    def edgar_only(self) -> list[dict[str, Any]]:
        """CIKs whose filings show an ending the vendor has no delisted lifecycle for."""
        linked = {s.cik.value for s in self.securities.values() if s.cik}
        out = []
        for filer in self.filers.values():
            if filer.cik in linked:
                continue
            endings = [
                f
                for f in filer.filings
                if self._unsealed(f.filed) and (f.form in ("25", "25-NSE") or f.has("2.01"))
            ]
            if endings:
                out.append(
                    {"cik": filer.cik, "name": filer.name, "filings": [f.cite for f in endings]}
                )
        return out

    def audit(self) -> dict[str, Any]:
        ended = [s for s in self.securities.values() if s.terminal is not None]
        classified = [s for s in ended if s.terminal.details["reason"] != "unknown"]
        mergers = [e for s in self.securities.values() for e in s.events if e.kind == "merger"]
        with_terms = [
            e
            for e in mergers
            if e.details.get("consideration") not in (None, "unknown") and not e.needs_review
        ]
        by_year: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for s in ended:
            year = (s.end or "")[:4]
            by_year[year]["delistings"] += 1
            by_year[year][s.terminal.details["reason"]] += 1
        queue = self.review_queue()
        return {
            "as_of": self.as_of,
            "securities": len(self.securities),
            "listed": sum(1 for s in self.securities.values() if s.end is None),
            "delistings": len(ended),
            "delistings_classified": len(classified),
            "delistings_classified_share": (len(classified) / len(ended)) if ended else None,
            "mergers": len(mergers),
            "mergers_with_terms": len(with_terms),
            "mergers_with_terms_share": (len(with_terms) / len(mergers)) if mergers else None,
            "reasons": {
                r: sum(1 for s in ended if s.terminal.details["reason"] == r)
                for r in (
                    "acquired",
                    "bankruptcy_or_for_cause",
                    "voluntary",
                    "exchange_move",
                    "unknown",
                )
            },
            "by_year": {y: dict(c) for y, c in sorted(by_year.items())},
            "unmatched": list(self.unmatched),
            "edgar_only": self.edgar_only(),
            "needs_review": len(queue),
            "review_queue": queue,
        }

    def defect_report(self) -> dict[str, Any]:
        """Every vendor file the identity rule flagged, with reason codes, gap rows, the
        action taken and the securities it became, under the rule's digest. A pure function
        of the visible rows: the same logs and ``as_of`` give the same report digest."""
        rule = self.identity_rule
        owner = {lc.entity: s.security_id for s in self.securities.values() for lc in s.lifecycles}
        files = []
        for entity in sorted(self.identity):
            entry = self.identity[entity]
            findings = [
                {**f, "security_ids": sorted({owner[e] for e in f["pieces"] if e in owner})}
                for f in entry["findings"]
            ]
            actions = sorted({f["action"] for f in findings})
            primary = next(a for a in ("excluded", "split", "needs_review") if a in actions)
            files.append(
                {
                    **entry,
                    "findings": findings,
                    "pieces": [
                        {**p, "security_id": owner.get(p["entity"])} for p in entry["pieces"]
                    ],
                    "reasons": sorted({f["code"] for f in findings}),
                    "actions": actions,
                    "action": primary,
                }
            )
        body: dict[str, Any] = {
            "version": DEFECT_REPORT_VERSION,
            "as_of": self.as_of,
            "rule_ref": rule.ref,
            "rule_digest": rule.digest,
            "rule": rule.content(),
            "files_scanned": self.scanned,
            "files_flagged": len(files),
            "by_reason": {
                code: sum(1 for f in files if code in f["reasons"]) for code in sorted(rule.actions)
            },
            "by_action": {
                action: sum(1 for f in files if f["action"] == action)
                for action in ("split", "excluded", "needs_review")
            },
            "files": files,
        }
        body["report_digest"] = digest(body)
        return body
