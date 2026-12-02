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
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

from tessera_trading_historicaldata.hdnet import COVERAGE_START

from tessera_control.dated_rows import DatedRow, DatedRowLog

from ._scope import digest, event_day, later, security_id
from .policy import DEFAULT_POLICY, FinalReturnPolicy

FAR_FUTURE = "2999-12-31T23:59:59Z"
LINK_GAP_DAYS = 5
MERGER_LOOKBACK_DAYS = 400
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
    first_trade: Cited | None = None  # value: close; cite: file#line; date in .day
    first_day: str | None = None
    last_trade: Cited | None = None
    last_day: str | None = None
    seen: str | None = None
    known_at: str = ""
    cite: str = ""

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
            "lifecycles": [lc.entity for lc in self.lifecycles],
            "status": "listed" if self.end is None else "ended",
            "end_reason": None if terminal is None else terminal.details.get("reason"),
            "flags": list(self.flags),
            "known_at": self.known_at,
        }


# -- reading the logs --------------------------------------------------------------------


def _attrs(row: DatedRow) -> dict[str, str]:
    return dict(row.attributes)


def _rows(log: DatedRowLog | None, as_of: str | None) -> list[DatedRow]:
    if log is None:
        return []
    return [view.row for view in log.as_of(as_of or FAR_FUTURE)]


def read_lifecycles(rows: Iterable[DatedRow]) -> dict[str, Lifecycle]:
    found: dict[str, Lifecycle] = {}
    for row in rows:
        if not row.field.startswith("vendor."):
            continue
        lc = found.setdefault(row.entity, Lifecycle(row.entity))
        lc.known_at = later(lc.known_at or None, row.known_at) or row.known_at
        attrs = _attrs(row)
        name = row.field.removeprefix("vendor.")
        if name == "seen":
            lc.seen = later(lc.seen, row.event_time)
        elif name in ("symbol", "status", "name", "type", "exchange", "figi"):
            setattr(lc, name, str(row.value))
            if name == "symbol":
                lc.cite = attrs.get("cite", "")
        elif name == "cik":
            lc.cik = Cited(str(row.value), row.known_at, attrs.get("cite", ""), "high")
        elif name == "symbol_since":
            lc.history.append((str(row.value), event_day(row.event_time)))
        elif name == "delisted_at":
            lc.delisted_at = str(row.value)
        elif name == "first_trade":
            lc.first_trade = Cited(row.value, row.known_at, attrs.get("cite", ""))
            lc.first_day = event_day(row.event_time)
        elif name == "last_trade":
            lc.last_trade = Cited(row.value, row.known_at, attrs.get("cite", ""))
            lc.last_day = event_day(row.event_time)
    for lc in found.values():
        lc.history.sort(key=lambda pair: pair[1])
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
        elif row.field == "edgar.tickers":
            filer.tickers = tuple(t for t in str(row.value).split("|") if t)
        elif row.field == "edgar.exchanges":
            filer.exchanges = tuple(e for e in str(row.value).split("|") if e)
        elif row.field == "edgar.former_name":
            filer.former_names.append((str(row.value), event_day(row.event_time)))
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
    import json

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
    ):
        self.as_of = as_of
        self.policy = policy
        self.filers = dict(filers)
        self.ticker_ciks = dict(ticker_ciks)
        self.resolutions = dict(resolutions)
        self.securities: dict[str, Security] = {}
        self.unmatched: list[dict[str, Any]] = []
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
    ) -> SecurityMaster:
        lifecycles = read_lifecycles(_rows(vendor, as_of))
        filers, tickers = read_filers(_rows(edgar, as_of))
        resolutions, _ = read_resolutions(_rows(review, as_of))
        return cls(lifecycles, filers, tickers, resolutions, as_of=as_of, policy=policy)

    # -- identity --------------------------------------------------------------------------

    def _link_cik(self, lc: Lifecycle) -> None:
        if lc.cik is not None:
            return
        mapped = self.ticker_ciks.get(lc.symbol.upper())
        if mapped is not None and lc.status == "active":
            lc.cik = replace(mapped, confidence="high")
            return
        holders = [f for f in self.filers.values() if lc.symbol.upper() in f.tickers]
        if len(holders) == 1:
            lc.cik = Cited(
                holders[0].cik,
                holders[0].known_at,
                f"sec:submissions/CIK{holders[0].cik}.json",
                "medium",
            )

    def _build(self, lifecycles: dict[str, Lifecycle]) -> None:
        for lc in lifecycles.values():
            self._link_cik(lc)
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
        chains = self._chains(list(primary.values()))
        for lc in orphan_renamed:
            chains.append(([lc], ["renamed_unlinked"]))
        for chain, flags in chains:
            self._security(chain, flags)
        self._acquirers()
        self._apply_resolutions()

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

    def _security(self, chain: list[Lifecycle], flags: list[str]) -> None:
        sid = security_id(chain[0].anchor)
        if sid in self.securities:  # two lifecycles with one anchor: never silently merged
            sid = security_id(chain[0].anchor + "|" + chain[0].entity)
            flags = [*flags, "anchor_collision"]
        security = Security(sid, chain[0].anchor, chain, flags=list(flags))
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
                        lc.cite or lc.entity,
                        "high" if lc.history else "medium",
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
        filings = filer.filings if filer else []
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
        merger_text = any(
            f.terms.get("mentions_merger") for f in deal_docs + has["2.01"] if f.terms
        )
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
        elif has["2.01"] or (deal_docs and merger_text):
            reason = "acquired"
            corroborated = bool(has["25-NSE"] or has["25"] or has["15"] or has["3.01"])
            confidence = "high" if has["2.01"] and corroborated else "medium"
            evidence = has["2.01"] + has["25-NSE"] + has["25"]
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
        details: dict[str, Any] = {
            "reason": reason,
            "last_trade_date": last.last_day,
            "last_close": None if last.last_trade is None else last.last_trade.value,
            "vendor_delisted_at": last.delisted_at,
            "exchange": last.exchange,
        }
        known_at = later(last.known_at, max((f.known_at for f in evidence), default=None))
        cites = [last.cite, last.last_trade.cite if last.last_trade else ""] + [
            f.cite for f in evidence
        ]
        if reason == "acquired":
            terms, terms_known, terms_cites, terms_notes, terms_ok = self._terms(
                has["2.01"] + deal_docs
            )
            details |= terms
            known_at = later(known_at, terms_known)
            cites += terms_cites
            notes += terms_notes
            self._event(
                security,
                "merger",
                end,
                dict(terms) | {"target": security.security_id},
                later(known_at, terms_known) or known_at,
                cites[2:] or cites,
                confidence="high" if terms_ok else "low",
                needs_review=not terms_ok,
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

    def _terms(self, filings: list[Filing]):
        """Deal terms from the parsed documents. Agreeing high-confidence parses only."""
        parsed = [f for f in filings if f.terms and f.terms.get("consideration") != "unknown"]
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
        return sorted(
            (s for s in self.securities.values() if s.listed_on(on)),
            key=lambda s: (s.ticker_on(on) or "", s.security_id),
        )

    def resolve(self, ticker: str, on: str) -> list[Security]:
        ticker = ticker.upper()
        return [s for s in self.securities.values() if (s.ticker_on(on) or "").upper() == ticker]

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
            endings = [f for f in filer.filings if f.form in ("25", "25-NSE") or f.has("2.01")]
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
