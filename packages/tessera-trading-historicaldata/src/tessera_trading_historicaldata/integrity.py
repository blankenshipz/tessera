"""Corporate-action integrity audit over daily rows, and the label-freeze rule.

For each lifecycle and each pair of consecutive priced days, the raw ratio is
``close_t / close_{t-1}`` and the vendor's implied factor is
``f_t = (adj_close_t / adj_close_{t-1}) / raw ratio``: 1 when nothing was adjusted.

``adj_*`` rewrites the past with every later action, so it is used here **only as an audit
oracle**. Nothing in this module returns an adjusted price, and none may become a feature.

=======================  ========  ==============================================================
Finding                  Excluded  When
=======================  ========  ==============================================================
``ca_unexplained``       yes       ``|f_t - 1| > 0.02`` with no split, cash dividend or
                                   ``ADJ:SPIN`` on ``t``
``ca_ratio_mismatch``    yes       the day's ``event_factor`` differs from ``f_t`` by over 2 %
``ca_unverifiable``      yes       the day's event has no computable factor (``ADJ:UNKNOWN``, a
                                   foreign currency, a dividend at or above the prior close)
``ca_unadjusted_drop``   no        raw return <= -33 % or >= +50 %, no event, ``f_t`` near 1
=======================  ========  ==============================================================

A pair whose two ``adj_close`` values come from different downloads has no common basis: it is
skipped and counted as ``ca_basis_mixed``. A pair without both values is ``ca_not_checked``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from tessera_control.dated_rows import parse_utc
from tessera_control.score_terms import DECLARATION_VERSION, declaration_bytes

from .returns import ReturnRefused, event_factor, has_spin

RULE_ID = "hdnet-ca-integrity-v1"
TOLERANCE = 0.02
DROP_RETURN = -0.33
RISE_RETURN = 0.50
LABEL_SETTLE = timedelta(days=90)
_EPSILON = 1e-9  # so a value exactly on a threshold is not decided by float rounding

CA_UNEXPLAINED = "ca_unexplained"
CA_RATIO_MISMATCH = "ca_ratio_mismatch"
CA_UNVERIFIABLE = "ca_unverifiable"
CA_UNADJUSTED_DROP = "ca_unadjusted_drop"
CA_BASIS_MIXED = "ca_basis_mixed"
CA_NOT_CHECKED = "ca_not_checked"
EXCLUDING = (CA_UNEXPLAINED, CA_RATIO_MISMATCH, CA_UNVERIFIABLE)
COUNTED = (*EXCLUDING, CA_UNADJUSTED_DROP, CA_BASIS_MIXED, CA_NOT_CHECKED)

_FIELDS = ("close", "adj_close", "split", "dividend", "dividend_type")


@dataclass(frozen=True)
class PriceDay:
    """One lifecycle day. ``adj_download`` identifies the download ``adj_close`` came from."""

    lifecycle: str
    day: str
    close: float | None = None
    adj_close: float | None = None
    adj_download: str | None = None
    split: str | None = None
    dividend: float | None = None
    dividend_type: str | None = None

    @property
    def has_event(self) -> bool:
        return bool(self.split) or self.dividend is not None or has_spin(self.dividend_type)


@dataclass(frozen=True)
class Finding:
    code: str
    lifecycle: str
    day: str
    raw_return: float
    implied_factor: float
    event_factor: float | None = None
    detail: str = ""

    @property
    def excluded(self) -> bool:
        return self.code in EXCLUDING

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "lifecycle": self.lifecycle,
            "day": self.day,
            "raw_return": self.raw_return,
            "implied_factor": self.implied_factor,
            "excluded": self.excluded,
        }
        if self.event_factor is not None:
            out["event_factor"] = self.event_factor
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class IntegrityReport:
    """``candidate_rows`` counts every priced day; ``clean`` holds the days that were actually
    checked and gave no finding, so a skipped day is never clean."""

    candidate_rows: int
    counts: Mapping[str, int]
    findings: tuple[Finding, ...]
    clean: frozenset[tuple[str, str]] = field(repr=False)

    @property
    def excluded(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted({(f.lifecycle, f.day) for f in self.findings if f.excluded}))

    @property
    def excluded_digest(self) -> str:
        """sha256 of the canonical JSON list of excluded ``[lifecycle, day]`` keys, sorted."""
        keys = json.dumps([list(key) for key in self.excluded], separators=(",", ":"))
        return hashlib.sha256(keys.encode("utf-8")).hexdigest()

    def is_clean(self, lifecycle: str, day: str) -> bool:
        return (lifecycle, day) in self.clean

    def to_json(self) -> dict[str, Any]:
        return {
            "rule_id": RULE_ID,
            "candidate_rows": self.candidate_rows,
            "clean_rows": len(self.clean),
            "counts": dict(sorted(self.counts.items())),
            "excluded_rows": len(self.excluded),
            "excluded_digest": self.excluded_digest,
            "findings": [finding.to_json() for finding in self.findings],
        }


def price_days(rows: Iterable[Any]) -> list[PriceDay]:
    """Daily ``PriceDay`` records from dated rows (or connector observations), one release per
    key: pass the rows visible at one decision time. ``adj_close`` is known at its download, so
    that time identifies the download. Only settled fields and dimension ``1d`` are read."""
    found: dict[tuple[str, str], PriceDay] = {}
    seen: set[tuple[str, str, str]] = set()
    for item in rows:
        row = getattr(item, "row", item)
        if row.dimension != "1d" or row.field not in _FIELDS or row.retracted:
            continue
        day = row.event_time[:10]
        if (row.entity, day, row.field) in seen:
            raise ValueError(f"two releases of {row.field} for {row.entity} on {day}")
        seen.add((row.entity, day, row.field))
        changes: dict[str, Any] = {row.field: row.value}
        if row.field == "adj_close":
            known = getattr(row, "known_at", None) or getattr(row, "source_known_at", None)
            changes["adj_download"] = known
        key = (row.entity, day)
        found[key] = replace(found.get(key, PriceDay(*key)), **changes)
    return [found[key] for key in sorted(found)]


def _usable(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def audit_corporate_actions(days: Iterable[PriceDay]) -> IntegrityReport:
    """Audit every lifecycle's consecutive priced days. Two rows for one day are refused."""
    ordered = sorted(days, key=lambda d: (d.lifecycle, d.day))
    counts = dict.fromkeys(COUNTED, 0)
    findings: list[Finding] = []
    clean: set[tuple[str, str]] = set()
    candidates = 0
    previous: PriceDay | None = None
    last_key: tuple[str, str] | None = None
    for current in ordered:
        key = (current.lifecycle, current.day)
        if key == last_key:
            raise ValueError(f"two rows for {current.lifecycle} on {current.day}")
        last_key = key
        if not _usable(current.close):
            continue
        candidates += 1
        before, previous = previous, current
        if before is None or before.lifecycle != current.lifecycle:
            continue  # a lifecycle's first day has no return to audit
        if not (_usable(before.adj_close) and _usable(current.adj_close)):
            counts[CA_NOT_CHECKED] += 1
            continue
        if before.adj_download is None or before.adj_download != current.adj_download:
            counts[CA_BASIS_MIXED] += 1
            continue
        finding = _check(before, current)
        if finding is None:
            clean.add(key)
        else:
            counts[finding.code] += 1
            findings.append(finding)
    return IntegrityReport(candidates, counts, tuple(findings), frozenset(clean))


def _check(before: PriceDay, current: PriceDay) -> Finding | None:
    ratio = current.close / before.close
    implied = (current.adj_close / before.adj_close) / ratio
    unadjusted = abs(implied - 1.0) <= TOLERANCE + _EPSILON

    def finding(code: str, factor: float | None = None, detail: str = "") -> Finding:
        return Finding(code, current.lifecycle, current.day, ratio - 1.0, implied, factor, detail)

    if not current.has_event and not unadjusted:
        return finding(CA_UNEXPLAINED)
    try:
        factor = event_factor(before.close, current.split, current.dividend, current.dividend_type)
    except ReturnRefused as error:
        return finding(CA_UNVERIFIABLE, detail=error.code)
    if current.has_event:
        if abs(factor / implied - 1.0) > TOLERANCE + _EPSILON:
            return finding(CA_RATIO_MISMATCH, factor)
        return None
    if ratio - 1.0 <= DROP_RETURN + _EPSILON or ratio - 1.0 >= RISE_RETURN - _EPSILON:
        return finding(CA_UNADJUSTED_DROP)
    return None


def row_exclusion_declaration(
    report: IntegrityReport,
    *,
    name: str,
    stage_key: str,
    rule_id: str = RULE_ID,
    basis_digest: str | None = None,
) -> dict[str, Any]:
    """The stage's ``row_exclusion`` declaration for this report (``scoring.declarations``).
    Write it with ``tessera_trading.write_declaration_output``. ``ca_unadjusted_drop`` days are
    in the report, not here."""
    declaration: dict[str, Any] = {
        "version": DECLARATION_VERSION,
        "kind": "row_exclusion",
        "name": name,
        "rule_id": rule_id,
        "stage_key": stage_key,
        "candidate_rows": report.candidate_rows,
        "excluded_rows": len(report.excluded),
        "excluded_digest": report.excluded_digest,
    }
    if basis_digest is not None:
        declaration["basis_digest"] = basis_digest
    declaration_bytes(declaration)  # core's own check: a malformed declaration raises here
    return declaration


# -- label freeze --------------------------------------------------------------------------


class LabelFreezeRefused(ValueError):  # noqa: N818 - condition name
    code = "label_provisional_not_clean"


def label_status(day: str, as_of: str | datetime) -> str:
    """``settled`` once ``day + 90 days <= as_of`` (the vendor's correction window has closed),
    else ``provisional``. ``day`` counts from its 00:00 UTC date label; ``as_of`` is a calendar
    day or a UTC instant."""
    if isinstance(as_of, datetime):
        moment = as_of
    else:
        moment = parse_utc(f"{as_of}T00:00:00Z" if len(as_of) == 10 else as_of, name="as_of")
    settles = date.fromisoformat(day) + LABEL_SETTLE
    settled = parse_utc(f"{settles.isoformat()}T00:00:00Z") <= moment
    return "settled" if settled else "provisional"


def require_label_freezable(
    report: IntegrityReport, lifecycle: str, day: str, as_of: str | datetime
) -> str:
    """The label's status, or ``LabelFreezeRefused`` for a provisional label whose name and day
    were not checked clean. Any finding blocks it, a reported ``ca_unadjusted_drop`` included:
    a split the vendor has not entered yet looks exactly like one. It can be frozen once
    settled; exclusion of a settled row is the declaration's job, not this one's."""
    status = label_status(day, as_of)
    if status == "provisional" and not report.is_clean(lifecycle, day):
        raise LabelFreezeRefused(
            f"{LabelFreezeRefused.code}: {lifecycle} {day} is provisional at {as_of} and the "
            "integrity check is not clean for it"
        )
    return status
