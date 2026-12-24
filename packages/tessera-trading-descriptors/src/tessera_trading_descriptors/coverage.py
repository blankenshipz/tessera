"""How many names each descriptor covers, by calendar year of ``as_of`` (UTC)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from tessera_trading_panel._common import digest

from ._common import DescriptorRefused
from .descriptors import DESCRIPTOR_FIELDS, DescriptorSet

COVERAGE_VERSION = "tessera-trading-descriptor-coverage-v1"


@dataclass(frozen=True)
class CoverageRow:
    """One descriptor in one year. The unit is one name at one ``as_of``: with a single ``as_of``
    in the year, ``observations`` equals ``names``."""

    year: int
    field: str
    dates: int  # as_of times in the year
    names: int  # distinct names reported at any of them
    observations: int  # names x the dates they were reported at
    covered: int  # observations that have a value
    reasons: dict[str, int] = field(default_factory=dict)  # why the others have none

    @property
    def fraction(self) -> float | None:
        """``covered / observations``; ``None`` when no name was reported."""
        return self.covered / self.observations if self.observations else None

    def to_json(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "field": self.field,
            "dates": self.dates,
            "names": self.names,
            "observations": self.observations,
            "covered": self.covered,
            "fraction": self.fraction,
            "reasons": self.reasons,
        }


@dataclass(frozen=True)
class CoverageReport:
    rows: tuple[CoverageRow, ...]  # by year, then in the order of DESCRIPTOR_FIELDS

    def row(self, year: int, field: str) -> CoverageRow:
        for item in self.rows:
            if (item.year, item.field) == (year, field):
                return item
        raise KeyError((year, field))

    def to_json(self) -> dict[str, Any]:
        return {"version": COVERAGE_VERSION, "rows": [item.to_json() for item in self.rows]}

    @property
    def digest(self) -> str:
        """sha256 of the canonical JSON."""
        return digest(self.to_json())


def coverage_report(sets: Iterable[DescriptorSet]) -> CoverageReport:
    """Coverage of ``sets``, which must share one rule and benchmark and have distinct times."""
    ordered = sorted(sets, key=lambda item: item.as_of)
    years: dict[int, list[DescriptorSet]] = {}
    for index, item in enumerate(ordered):
        if index and item.as_of == ordered[index - 1].as_of:
            raise DescriptorRefused("as_of_repeated", f"{item.as_of} is given twice")
        if (item.rule, item.benchmark) != (ordered[0].rule, ordered[0].benchmark):
            raise DescriptorRefused("rule_mixed", "the sets were made with different rules")
        years.setdefault(item.as_of.year, []).append(item)
    rows = []
    for year, found in years.items():
        reported = [name for item in found for name in item.names]
        for descriptor in DESCRIPTOR_FIELDS:
            reasons = Counter(
                name[descriptor].reason for name in reported if not name[descriptor].covered
            )
            rows.append(
                CoverageRow(
                    year=year,
                    field=descriptor,
                    dates=len(found),
                    names=len({name.security for name in reported}),
                    observations=len(reported),
                    covered=len(reported) - reasons.total(),
                    reasons={str(reason): reasons[reason] for reason in sorted(reasons, key=str)},
                )
            )
    return CoverageReport(tuple(rows))
