"""Input rows: company facts, security identities and market data, each with a ``known_at``.

Every input becomes a ``PitRow``, so the panel package's as-of rule is the only selection rule:
per key, the latest release with ``known_at <= as_of``. Of two rows of one key known at the same
instant the higher release number wins, then the higher accession number compared as text. Two
different rows that still tie are refused (``release_ambiguous``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from tessera_trading_panel import Panel, PanelRefused, PitRow, canonical_bytes
from tessera_trading_panel._common import check_day
from tessera_trading_panel.pit import DAILY

from ._common import DescriptorRefused, attributes_of, reader

FILER_SIC_FIELD = "edgar.filer_sic"
CLOSE, TOTAL_RETURN, SPLIT = "close", "total_return", "split_multiplier"
MARKET_FIELDS = (CLOSE, TOTAL_RETURN, SPLIT)
_START = "start="
_BAD_END = "end_after_filed_implausible"  # set by the company facts connector


def _midnight(day: Any) -> Any:
    return f"{day}T00:00:00Z" if isinstance(day, str) and len(day) == 10 else day


def _text(owner: str, **values: Any) -> None:
    for name, value in values.items():
        if not isinstance(value, str):
            raise DescriptorRefused("row_malformed", f"{owner} {name} must be text")


def entity_of_cik(cik: int | str) -> str:
    """``sec-cik:##########``, the entity the EDGAR connectors write."""
    text = str(cik).strip()
    if isinstance(cik, bool) or not (text.isascii() and text.isdigit()) or not 0 < int(text) < 1e10:
        raise DescriptorRefused("row_malformed", f"{cik!r} is not a CIK")
    return f"sec-cik:{int(text):010d}"


@dataclass(frozen=True)
class FactRow:
    """One release of one company fact. ``period_start`` is empty for a balance on a day.
    ``member`` is a further dimension, such as a share class; it is empty for the whole company.

    ``bad_period`` marks a connector row whose period start is impossible (after its end, or no
    real day) or whose end the connector flagged as mistyped. Public filings contain a few; such a
    row is kept and counted but never used (``unusable``)."""

    entity: str
    field: str  # taxonomy/Concept/unit
    period_end: str
    known_at: str
    value: Any
    period_start: str = ""
    member: str = ""
    accession: str = ""
    form: str = ""
    release: int = 0
    retracted: bool = False
    bad_period: bool = False

    def __post_init__(self) -> None:
        _text(
            "fact",
            period_start=self.period_start,
            member=self.member,
            accession=self.accession,
            form=self.form,
        )
        if self.member.startswith(_START):
            raise DescriptorRefused("row_malformed", "a period start is not a member")
        _ = self.pit  # validates the rest
        check_day(self.period_end, "period_end")
        if self.bad_period or not self.period_start:
            return
        if check_day(self.period_start, "period_start") > self.period_end:
            raise DescriptorRefused("row_malformed", f"{self.field} ends before it starts")

    @cached_property
    def pit(self) -> PitRow:
        start = self.period_start and f"{_START}{self.period_start}"
        return PitRow(
            entity=self.entity,
            field=self.field,
            event_time=_midnight(self.period_end),
            known_at=self.known_at,
            value=self.value,
            dimension=";".join(part for part in (start, self.member) if part),
            release=self.release,
            vintage_id=self.accession,
            retracted=self.retracted,
        )

    @property
    def unusable(self) -> bool:
        """A ``bad_period``, or a period that ends after the (UTC) day the fact became known: no
        balance or result is reported before its day, so the date is mistyped."""
        return self.bad_period or self.period_end > self.pit.known.date().isoformat()

    @classmethod
    def of(cls, item: Any) -> FactRow:
        """From a ``FactRow``, a mapping, or a dated row of the company facts connector (period
        end in ``event_time``, ``start=YYYY-MM-DD`` in ``dimension``, ``accn`` and ``form`` in
        ``attributes``). A period that cannot be is refused when given as ``period_start`` and
        only marked ``bad_period`` when it comes from a connector's ``dimension``. A row with the
        connector's ``end_after_filed_implausible`` attribute is marked too."""
        if isinstance(item, FactRow):
            return item
        read = reader(item)
        extra = attributes_of(read)
        start, member = split_dimension(read("dimension", ""))
        end = str(read("period_end", read("event_time", "")))[:10]
        return cls(
            entity=read("entity"),
            field=read("field"),
            period_end=end,
            known_at=read("known_at"),
            value=read("value"),
            period_start=read("period_start", start),
            member=read("member", member),
            accession=read("accession", extra.get("accn") or read("vintage_id", "")),
            form=read("form", extra.get("form", "")),
            release=read("release", read("release_seq", 0)),
            retracted=read("retracted", False),
            bad_period=str(extra.get(_BAD_END)).lower() == "true"
            or read(
                "bad_period", bool(start) and not read("period_start") and _impossible(start, end)
            ),
        )


def _impossible(start: str, end: str) -> bool:
    try:
        return check_day(start) > end
    except PanelRefused:
        return True


def split_dimension(dimension: str) -> tuple[str, str]:
    """``(period start, member)`` of a fact's dimension text."""
    if not dimension.startswith(_START):
        return "", dimension
    start, _, member = dimension.removeprefix(_START).partition(";")
    return start, member


@dataclass(frozen=True)
class IdentityRecord:
    """Which company (``entity``, "" when none is known) a security belongs to from ``effective``
    on, and its SIC code if the source gives one. ``effective`` defaults to the ``known_at`` day.

    ``security`` must be the id used in the market rows. A corrected record repeats ``effective``
    with a later ``known_at``; a new ticker or owner is a new ``effective`` day."""

    security: str
    entity: str
    known_at: str
    sic: Any = None
    sic_description: str = ""
    symbol: str = ""
    effective: str = ""
    release: int = 0
    retracted: bool = False

    def __post_init__(self) -> None:
        _text(
            "identity",
            entity=self.entity,
            sic_description=self.sic_description,
            symbol=self.symbol,
            effective=self.effective,
        )
        if self.sic is not None and (
            isinstance(self.sic, bool) or not isinstance(self.sic, int | str)
        ):
            raise DescriptorRefused("row_malformed", "identity sic must be text or an integer")
        _ = self.pit

    @cached_property
    def pit(self) -> PitRow:
        body = {
            "entity": self.entity,
            "sic": "" if self.sic is None else str(self.sic).strip(),
            "sic_description": self.sic_description,
            "symbol": self.symbol,
        }
        return PitRow(
            entity=self.security,
            field="identity",
            event_time=_midnight(self.effective or str(self.known_at)[:10]),
            known_at=self.known_at,
            value=canonical_bytes(body).decode("ascii"),
            release=self.release,
            retracted=self.retracted,
        )

    @classmethod
    def of(cls, item: Any) -> IdentityRecord:
        """From an ``IdentityRecord`` or a mapping, which may give ``cik`` instead of ``entity``."""
        if isinstance(item, IdentityRecord):
            return item
        read = reader(item)
        cik = read("cik")
        return cls(
            security=read("security"),
            entity=read("entity", "" if cik is None else entity_of_cik(cik)),
            known_at=read("known_at"),
            sic=read("sic"),
            sic_description=read("sic_description", ""),
            symbol=read("symbol", ""),
            effective=read("effective", ""),
            release=read("release", 0),
            retracted=read("retracted", False),
        )


def identity_body(row: PitRow) -> dict[str, str]:
    return json.loads(str(row.value))


def _market_row(item: Any) -> PitRow:
    """A market row; an empty dimension means daily."""
    row = PitRow.of(item)
    return row if row.dimension else replace(row, dimension=DAILY)


def _classification_row(item: Any) -> PitRow:
    row = PitRow.of(item)
    if row.field != FILER_SIC_FIELD:
        raise DescriptorRefused("row_malformed", f"{row.field} is not {FILER_SIC_FIELD}")
    return row


@dataclass(frozen=True)
class DescriptorInputs:
    """Everything known up to some cut. Rows may come in any order.

    ``market`` is a ``Panel``, or dated rows keyed by security and session with the fields
    ``close`` (raw, never adjusted), ``total_return`` (into the session) and ``split_multiplier``
    (new shares per old, on the ex-date). Other fields are ignored. ``classifications`` are the
    ``edgar.filer_sic`` rows of the EDGAR submissions connector."""

    facts: tuple[Any, ...] = ()
    identities: tuple[Any, ...] = ()
    market: Panel | tuple[Any, ...] = ()
    classifications: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "facts", tuple(FactRow.of(item) for item in self.facts))
        object.__setattr__(
            self, "identities", tuple(IdentityRecord.of(item) for item in self.identities)
        )
        if not isinstance(self.market, Panel):
            if isinstance(self.market, Mapping):
                raise DescriptorRefused("row_malformed", "market must be a Panel or rows")
            object.__setattr__(self, "market", tuple(_market_row(item) for item in self.market))
        object.__setattr__(
            self,
            "classifications",
            tuple(_classification_row(item) for item in self.classifications),
        )
