"""Per-name descriptors at one ``as_of``, each a value or an explicit reason why there is none.

==================  ====================================================================
Field               Value
==================  ====================================================================
market_cap          company shares outstanding, split-adjusted to the price day, x price
sector              SIC division of the company, or ``unmapped``
beta                slope of the name's returns on the market's over the trailing window
book_to_market      latest stockholders' equity / market cap
earnings_to_price   latest full year of net income / market cap
gross_margin        gross profit / revenue of the same year
operating_margin    operating income / revenue of the same year
net_margin          net income / revenue of the same year
==================  ====================================================================

Nothing known after ``as_of`` is read, so later filings, restatements, identity changes and
prices never alter an earlier result. A missing value is ``None`` (``unmapped`` for the sector)
with a reason; it is never 0 and never filled in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from typing import Any

from tessera_connector_edgar import UNMAPPED, normalize_sic, sic_major_group, sic_sector
from tessera_trading_panel import PitRow, as_of_view
from tessera_trading_panel._common import digest, parse_moment, utc_text

from ._common import DescriptorRefused, Missing
from .fundamentals import Amount, FactsView
from .inputs import DescriptorInputs, identity_body
from .market import MarketView
from .rules import DescriptorRule

DESCRIPTORS_VERSION = "tessera-trading-descriptors-v1"
DESCRIPTOR_FIELDS = (
    "market_cap",
    "sector",
    "beta",
    "book_to_market",
    "earnings_to_price",
    "gross_margin",
    "operating_margin",
    "net_margin",
)

SPLIT_FLAGS = ("splits_unsettled", "split_history_short")  # doubts about the split multiplier


@dataclass(frozen=True)
class DescriptorValue:
    """``reason`` is ``None`` exactly when the descriptor is covered. ``evidence`` names the
    periods, amounts and filings behind a value."""

    field: str
    value: float | str | None
    reason: str | None = None
    detail: str = ""
    evidence: Mapping[str, Any] = dataclass_field(default_factory=dict)

    @property
    def covered(self) -> bool:
        return self.reason is None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"value": self.value}
        if self.reason is not None:
            out |= {"reason": self.reason, "detail": self.detail}
        if self.evidence:
            out["evidence"] = dict(self.evidence)
        return out


@dataclass(frozen=True)
class NameDescriptors:
    security: str
    entity: str  # "" when no company is known
    symbol: str
    values: Mapping[str, DescriptorValue]

    def __getitem__(self, field: str) -> DescriptorValue:
        return self.values[field]

    @property
    def missing(self) -> dict[str, str]:
        """``{field: reason}`` of every descriptor without a value."""
        return {f: v.reason for f, v in self.values.items() if v.reason is not None}

    def to_json(self) -> dict[str, Any]:
        return {
            "security": self.security,
            "entity": self.entity,
            "symbol": self.symbol,
            "values": {field: value.to_json() for field, value in self.values.items()},
        }


@dataclass(frozen=True)
class DescriptorSet:
    """Every name's descriptors at one ``as_of``, sorted by security."""

    as_of: datetime
    names: tuple[NameDescriptors, ...]
    rule: DescriptorRule
    benchmark: str | None = None
    bad_period_facts: int = 0  # fact rows known by then and ignored for an impossible period

    def __getitem__(self, security: str) -> NameDescriptors:
        for name in self.names:
            if name.security == security:
                return name
        raise KeyError(security)

    @property
    def unmapped(self) -> dict[str, dict[str, str]]:
        """``{security: {field: reason}}`` for every name that lacks at least one descriptor."""
        return {name.security: name.missing for name in self.names if name.missing}

    def to_json(self) -> dict[str, Any]:
        return {
            "version": DESCRIPTORS_VERSION,
            "as_of": utc_text(self.as_of),
            "benchmark": self.benchmark,
            "rule": self.rule.to_json(),
            "bad_period_facts": self.bad_period_facts,
            "names": [name.to_json() for name in self.names],
            "unmapped": self.unmapped,
        }

    @property
    def digest(self) -> str:
        """sha256 of the canonical JSON."""
        return digest(self.to_json())


Found = tuple[float | str, dict[str, Any]]


def compute_descriptors(
    inputs: DescriptorInputs,
    as_of: str | datetime,
    *,
    names: Iterable[str] | None = None,
    rule: DescriptorRule | None = None,
    benchmark: str | None = None,
) -> DescriptorSet:
    """The descriptors knowable at ``as_of`` (UTC; a bare day means its 00:00).

    ``names`` are the securities to report. Pass the universe you use, so that a name nothing is
    known about is listed too; by default it is every security with an identity, price or return
    known at ``as_of``. ``benchmark`` is the security whose returns are the market for beta; by
    default the market is the equal-weighted return of every security in the market data. One with
    no returns anywhere in ``inputs`` is refused (``missing_benchmark``)."""
    rule = rule or DescriptorRule()
    moment = parse_moment(as_of, "as_of")
    market = MarketView(inputs.market, moment)
    if benchmark is not None:
        MarketView.check_benchmark(inputs.market, benchmark)
    facts = FactsView(inputs.facts, moment, rule)
    identities = _latest((record.pit for record in inputs.identities), moment)
    filer_sics = _latest(inputs.classifications, moment)
    if names is None:
        listed = sorted((market.securities | set(identities)) - {benchmark})
    else:
        if isinstance(names, str):
            raise DescriptorRefused("parameter_invalid", "names must be a list of securities")
        listed = sorted(names)
        if len(set(listed)) != len(listed):
            raise DescriptorRefused("name_repeated", "a security is asked for twice")
    window = market.window(rule.beta, benchmark)

    def describe(security: str) -> NameDescriptors:
        row = identities.get(security)
        body = {} if row is None else identity_body(row)
        entity = body.get("entity", "")

        def company() -> str:
            if row is None:
                raise Missing("missing_identity", f"{security} has no identity known")
            if not entity:
                raise Missing("missing_entity", f"{security} is linked to no company")
            return entity

        def market_cap() -> Found:
            shares = facts.balance(company(), rule.shares_fields, "shares", members=True)
            if shares.value <= 0:
                raise Missing("shares_not_positive", f"shares on {shares.end} are not positive")
            price = market.price(security, rule.max_price_age_days)
            split = market.split_factor(security, shares.end, price.session)
            evidence = {
                "shares": _amount(shares),
                "price": price.value,
                "price_session": price.session.isoformat(),
                "split_multiplier": split.multiplier,
            }
            if split.unsettled:
                evidence["splits_unsettled"] = True
            if split.short:
                evidence["split_history_short"] = True
            return shares.value * split.multiplier * price.value, evidence

        def sector() -> Found:
            if row is None:
                raise Missing("missing_identity", f"{security} has no identity known")
            code, source = body["sic"], "identity"
            description = body["sic_description"]
            filer = filer_sics.get(entity)
            if not code and filer is not None:
                code, source = str(filer.value or ""), "filer"
                description = ""
            if not code:
                raise Missing("missing_sic", f"{security} has no SIC code known")
            if not normalize_sic(code):
                raise Missing("invalid_sic", f"{code[:20]!r} is not a SIC code")
            found = sic_sector(code)
            if found == UNMAPPED:
                raise Missing("unmapped_sic", f"SIC {normalize_sic(code)} is in no division")
            evidence = {
                "sic": normalize_sic(code),
                "sic_major_group": sic_major_group(code),
                "sic_source": source,
            }
            if description:
                evidence["sic_description"] = description
            return found, evidence

        def beta() -> Found:
            fit = market.beta(security, window, rule.beta, rule.max_price_age_days)
            return fit.value, {
                "observations": fit.observations,
                "first_session": fit.first,
                "last_session": fit.last,
            }

        def over_cap(read: Callable[[], Amount], label: str) -> Callable[[], Found]:
            def compute() -> Found:
                amount = read()
                cap, behind = market_cap()
                assert isinstance(cap, float)
                evidence = {label: _amount(amount), "market_cap": cap}
                evidence |= {flag: True for flag in SPLIT_FLAGS if flag in behind}
                return amount.value / cap, evidence

            return compute

        def margin(fields: tuple[str, ...], label: str) -> Callable[[], Found]:
            def compute() -> Found:
                top, revenue = facts.ratio(company(), fields, label)
                evidence = {label: _amount(top), "revenue": _amount(revenue)}
                return top.value / revenue.value, evidence

            return compute

        makers: dict[str, Callable[[], Found]] = {
            "market_cap": market_cap,
            "sector": sector,
            "beta": beta,
            "book_to_market": over_cap(
                lambda: facts.balance(company(), rule.equity_fields, "equity"), "equity"
            ),
            "earnings_to_price": over_cap(
                lambda: facts.flow(company(), rule.net_income_fields, "net_income"), "net_income"
            ),
            "gross_margin": margin(rule.gross_profit_fields, "gross_profit"),
            "operating_margin": margin(rule.operating_income_fields, "operating_income"),
            "net_margin": margin(rule.net_income_fields, "net_income"),
        }
        values: dict[str, DescriptorValue] = {}
        for field in DESCRIPTOR_FIELDS:
            try:
                value, evidence = makers[field]()
            except Missing as error:
                empty = UNMAPPED if field == "sector" else None
                values[field] = DescriptorValue(field, empty, error.reason, error.detail)
            else:
                values[field] = DescriptorValue(field, value, evidence=evidence)
        return NameDescriptors(security, entity, body.get("symbol", ""), values)

    bad = sum(fact.unusable and fact.pit.known <= moment for fact in inputs.facts)
    return DescriptorSet(moment, tuple(describe(name) for name in listed), rule, benchmark, bad)


def descriptor_history(
    inputs: DescriptorInputs,
    as_ofs: Iterable[str | datetime],
    *,
    names: Iterable[str] | None = None,
    rule: DescriptorRule | None = None,
    benchmark: str | None = None,
) -> tuple[DescriptorSet, ...]:
    """:func:`compute_descriptors` at each ``as_of``, each on its own."""
    asked = names if names is None or isinstance(names, str) else tuple(names)
    return tuple(
        compute_descriptors(inputs, as_of, names=asked, rule=rule, benchmark=benchmark)
        for as_of in as_ofs
    )


def _latest(rows: Iterable[PitRow], moment: datetime) -> dict[str, PitRow]:
    """Each entity's row with the latest effective time that is known and has begun."""
    out: dict[str, PitRow] = {}
    limit = utc_text(moment.replace(microsecond=0))
    for row in as_of_view(rows, moment).values():
        if row.event_time > limit:
            continue
        held = out.get(row.entity)
        if held is None or row.event_time > held.event_time:
            out[row.entity] = row
    return out


def _amount(amount: Amount) -> dict[str, Any]:
    out: dict[str, Any] = {
        "value": amount.value,
        "field": amount.field,
        "basis": amount.basis,
        "period_end": amount.end.isoformat(),
        "known_at": utc_text(amount.known),
    }
    if amount.start is not None:
        out["period_start"] = amount.start.isoformat()
    if amount.members:
        out["members"] = list(amount.members)
    if amount.superseded:
        out["superseded_quarters"] = [end.isoformat() for end in amount.superseded]
    if amount.ignored_members:
        out["ignored_newer_members"] = list(amount.ignored_members)
    accessions = sorted({row.vintage_id for row in amount.rows if row.vintage_id})
    if accessions:
        out["accessions"] = accessions
    return out
