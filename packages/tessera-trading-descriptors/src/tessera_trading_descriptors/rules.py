"""The parameters of a descriptor run. They travel with the result, so a value says how it
was made."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any

from tessera_trading_panel import BetaRule

from ._common import DescriptorRefused


@dataclass(frozen=True)
class DescriptorRule:
    """Each ``*_fields`` tuple lists alternatives in order of preference: the latest period end
    wins, then the amount known last, then the earlier entry. Ages are calendar days at ``as_of``.

    ``max_fact_age_days`` covers an annual filer: a year-end balance stays the latest one for
    about a year plus the filing delay."""

    beta: BetaRule = field(default_factory=BetaRule)
    max_price_age_days: int = 7
    max_fact_age_days: int = 550
    shares_fields: tuple[str, ...] = ("dei/EntityCommonStockSharesOutstanding/shares",)
    equity_fields: tuple[str, ...] = ("us-gaap/StockholdersEquity/USD",)
    revenue_fields: tuple[str, ...] = (
        "us-gaap/Revenues/USD",
        "us-gaap/RevenueFromContractWithCustomerExcludingAssessedTax/USD",
        "us-gaap/SalesRevenueNet/USD",
    )
    net_income_fields: tuple[str, ...] = ("us-gaap/NetIncomeLoss/USD",)
    gross_profit_fields: tuple[str, ...] = ("us-gaap/GrossProfit/USD",)
    operating_income_fields: tuple[str, ...] = ("us-gaap/OperatingIncomeLoss/USD",)

    def __post_init__(self) -> None:
        if not isinstance(self.beta, BetaRule):
            raise DescriptorRefused("parameter_invalid", "beta must be a BetaRule")
        for name in ("max_price_age_days", "max_fact_age_days"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise DescriptorRefused("parameter_invalid", f"{name} must be a whole number >= 0")
        for item in fields(self):
            if not item.name.endswith("_fields"):
                continue
            names = getattr(self, item.name)
            if isinstance(names, str) or not names or not all(isinstance(n, str) for n in names):
                raise DescriptorRefused("parameter_invalid", f"{item.name} must list fact fields")
            object.__setattr__(self, item.name, tuple(names))

    @property
    def fact_fields(self) -> frozenset[str]:
        return frozenset(
            name
            for item in fields(self)
            if item.name.endswith("_fields")
            for name in getattr(self, item.name)
        )

    def to_json(self) -> dict[str, Any]:
        return asdict(self)
