"""Corporate-action integrity audit over daily rows, and the label-freeze rule.

Rule ``hdnet-ca-integrity-v2``. For each lifecycle and each pair of consecutive priced days, the
raw ratio is ``close_t / close_{t-1}`` and the vendor's implied factor is
``f_t = (adj_close_t / adj_close_{t-1}) / raw ratio``: 1 when nothing was adjusted.

``adj_*`` rewrites the past with every later action, so it is used here **only as an audit
oracle**. Nothing in this module returns an adjusted price, and none may become a feature.

=========================  ========  =============================================================
Finding                    Excluded  When
=========================  ========  =============================================================
``ca_unexplained``         yes       ``|f_t - 1| > 0.02`` with no split, cash dividend or
                                     ``ADJ:SPIN`` in the pair
``ca_ratio_mismatch``      yes       the pair's ``span_event_factor`` differs from ``f_t`` by
                                     over 2 %
``ca_unverifiable``        yes       an event has no computable factor (``ADJ:UNKNOWN``, a
                                     foreign currency, a dividend at or above the prior close),
                                     or a manifest correction could not be applied safely
``ca_spin_value_omitted``  yes       the factor matches, but the pair has an ``ADJ:SPIN``: the
                                     vendor gives no value for the distributed shares, so the
                                     return is wrong by that value
``ca_unadjusted_drop``     no        raw return <= -33 % or >= +50 %, no event, ``f_t`` near 1
=========================  ========  =============================================================

**A pair's events** are those of ``t`` and those *carried* from the unpriced days between the two
closes (no usable close: a halt or an event-only row). Label such a pair with
``span_total_return(..., carried=pair.carried)`` over ``priced_pairs``: ``total_return`` with only
the end day's cells omits the carried events even where the pair is clean. An event before a
lifecycle's first priced day has no earlier price and is dropped. One after its last priced day is
still open: no return includes it yet, so it changes no verdict and is counted as
``ca_event_pending``; the next close, if one comes, pairs it.

**Adjustment basis.** Two ``adj_close`` values are comparable when one download gave both. A day's
basis is the latest visible delivery (``hdnet.DELIVERY_FIELD``) covering it, unless its value is
newer than that delivery; without one it is the value's own ``known_at``. A pair with two bases is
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

from tessera_control.connector_kit import ConnectorError
from tessera_control.dated_rows import parse_utc
from tessera_control.score_terms import DECLARATION_VERSION, declaration_bytes

from .hdnet import (
    DELIVERY_FIELD,
    ENTITY,
    EVENTS,
    LIFECYCLE_ENTITY,
    dividend_type_has_cash,
    parse_delivery,
)
from .returns import ReturnRefused, has_spin, span_event_factor, split_multiplier

RULE_ID = "hdnet-ca-integrity-v2"
TOLERANCE = 0.02
DROP_RETURN = -0.33
RISE_RETURN = 0.50
LABEL_SETTLE = timedelta(days=90)
_EPSILON = 1e-9  # so a value exactly on a threshold is not decided by float rounding

CA_UNEXPLAINED = "ca_unexplained"
CA_RATIO_MISMATCH = "ca_ratio_mismatch"
CA_UNVERIFIABLE = "ca_unverifiable"
CA_SPIN_VALUE_OMITTED = "ca_spin_value_omitted"
CA_UNADJUSTED_DROP = "ca_unadjusted_drop"
CA_BASIS_MIXED = "ca_basis_mixed"
CA_NOT_CHECKED = "ca_not_checked"
CA_EVENT_PENDING = "ca_event_pending"
EXCLUDING = (CA_UNEXPLAINED, CA_RATIO_MISMATCH, CA_UNVERIFIABLE, CA_SPIN_VALUE_OMITTED)
COUNTED = (*EXCLUDING, CA_UNADJUSTED_DROP, CA_BASIS_MIXED, CA_NOT_CHECKED, CA_EVENT_PENDING)

_FIELDS = ("close", "adj_close", "split", "dividend", "dividend_type")
_SYMBOL_FIELD = "lifecycle.symbol"
_CORRECTION = "correction."
_CROSS_SECTION = f"{ENTITY}xs:"


@dataclass(frozen=True)
class PriceDay:
    """One lifecycle day. ``adj_download`` identifies the download ``adj_close`` is based on.
    ``event_problem`` says why the day's events cannot be trusted; the audit then never calls a
    pair that includes the day clean. ``known_through`` is when the latest of all the rows given to
    ``price_days`` became known; it says what the day was read from and is not part of its value."""

    lifecycle: str
    day: str
    close: float | None = None
    adj_close: float | None = None
    adj_download: str | None = None
    split: str | None = None
    dividend: float | None = None
    dividend_type: str | None = None
    event_problem: str | None = None
    known_through: str | None = field(default=None, compare=False)

    @property
    def has_event(self) -> bool:
        return bool(self.split) or self.dividend is not None or has_spin(self.dividend_type)


@dataclass(frozen=True)
class PricedPair:
    """Two consecutive priced days of one lifecycle, and the unpriced days between them that hold
    an event, oldest first: the ``carried`` argument of ``span_total_return``."""

    before: PriceDay
    current: PriceDay
    carried: tuple[PriceDay, ...] = ()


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
    checked and gave no finding, so a skipped day is never clean. ``known_through`` is when the
    latest row behind the audit became known, or None when that is not recorded. A clean audit
    says nothing about a value computed from fewer rows, for example before a correction."""

    candidate_rows: int
    counts: Mapping[str, int]
    findings: tuple[Finding, ...]
    clean: frozenset[tuple[str, str]] = field(repr=False)
    known_through: str | None = None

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
        out: dict[str, Any] = {
            "rule_id": RULE_ID,
            "candidate_rows": self.candidate_rows,
            "clean_rows": len(self.clean),
            "counts": dict(sorted(self.counts.items())),
            "excluded_rows": len(self.excluded),
            "excluded_digest": self.excluded_digest,
            "findings": [finding.to_json() for finding in self.findings],
        }
        if self.known_through is not None:
            out["known_through"] = self.known_through
        return out


def _known(row: Any) -> str | None:
    return getattr(row, "known_at", None) or getattr(row, "source_known_at", None)


def _latest(times: set[str | None]) -> str | None:
    """The latest time, or None when there is none or any is missing."""
    return None if not times or None in times else max(times, key=parse_utc)


def price_days(rows: Iterable[Any]) -> list[PriceDay]:
    """Daily ``PriceDay`` records from dated rows (or connector observations), one release per
    key: pass the rows visible at one decision time. Only settled fields of dimension ``1d`` give
    values. Three other kinds of row are used when passed, and nothing is looked up elsewhere:

    * ``hdnet.DELIVERY_FIELD`` rows set the adjustment basis (module docstring).
    * The manifest's ``correction.*`` rows replace a day's event cells; ``""`` withdraws one. A
      cell is corrected only when the correction became known after the cell's own row. A cell
      without a row takes the correction as it is.
    * ``lifecycle.symbol`` rows say which lifecycle a correction, which names a symbol, is about.

    A correction reaches a lifecycle whose symbol matches and whose passed days span its date.
    Cross-section (``xs:``) and connector version 1-2 entities carry the symbol in their name. The
    three entity kinds are resolved separately, because one log can hold the same listing in each.
    When a correction cannot be applied safely the cells stay and ``event_problem`` is set, so
    the audit gives ``ca_unverifiable``:

    * ``correction_ambiguous``: two lifecycles of one kind match.
    * ``correction_unmapped``: none matches, and this lifecycle's symbol is not among the rows.
    * ``correction_malformed``: the corrected cells are not a valid event, or a row has no time
      to order the two by.

    A correction whose symbol matches none of the passed lifecycles, all of known symbol, is
    ignored. That includes one filed under a symbol the lifecycle no longer uses."""
    found: dict[tuple[str, str], PriceDay] = {}
    known: dict[tuple[str, str, str], str | None] = {}
    seen: set[tuple[str, str, str]] = set()
    deliveries: dict[str, list[tuple[str, str, str]]] = {}
    symbols: dict[str, str] = {}
    corrections: dict[tuple[str, str], dict[str, tuple[str, str | None]]] = {}
    times: set[str | None] = set()  # of every row given, so an ignored one counts as seen too
    for item in rows:
        row = getattr(item, "row", item)
        times.add(_known(row))
        daily = row.dimension == "1d" and (row.field in _FIELDS or row.field == DELIVERY_FIELD)
        corrected = row.field.removeprefix(_CORRECTION)
        correcting = (
            row.field.startswith(_CORRECTION)
            and corrected in EVENTS
            and row.entity.startswith(_CROSS_SECTION)
        )
        if row.retracted or not (daily or correcting or row.field == _SYMBOL_FIELD):
            continue
        day = row.event_time[:10]
        if (row.entity, day, row.field) in seen:
            raise ValueError(f"two releases of {row.field} for {row.entity} on {day}")
        seen.add((row.entity, day, row.field))
        if row.field == DELIVERY_FIELD:
            deliveries.setdefault(row.entity, []).append(parse_delivery(row.value))
        elif row.field == _SYMBOL_FIELD:
            symbols[row.entity] = str(row.value)
        elif correcting:
            key = (row.entity.removeprefix(_CROSS_SECTION), day)
            corrections.setdefault(key, {})[corrected] = (str(row.value or ""), _known(row))
        else:
            key = (row.entity, day)
            known[(*key, row.field)] = _known(row)
            changes: dict[str, Any] = {row.field: row.value}
            if row.field == "adj_close":
                changes["adj_download"] = _known(row)
            found[key] = replace(found.get(key, PriceDay(*key)), **changes)
    for key, record in found.items():
        if record.adj_download is not None and record.lifecycle in deliveries:
            basis = _basis(record.day, record.adj_download, deliveries[record.lifecycle])
            found[key] = replace(record, adj_download=basis)
    if corrections:
        _apply_corrections(found, known, symbols, corrections)
    through = _latest(times)
    return [replace(found[key], known_through=through) for key in sorted(found)]


def _basis(day: str, value_known: str, deliveries: list[tuple[str, str, str]]) -> str:
    """The latest delivery covering ``day``. Every value visible after a delivery equals the
    delivery's own, whenever it was first stored, except one that became known later still."""
    covering = [download for first, last, download in deliveries if first <= day <= last]
    if not covering:
        return value_known
    latest = max(covering, key=parse_utc)
    return latest if parse_utc(value_known) <= parse_utc(latest) else value_known


def _entity_symbol(entity: str, symbols: Mapping[str, str]) -> tuple[str, str | None]:
    """``(entity kind, symbol)``; the symbol is None when the rows do not say."""
    if entity.startswith(_CROSS_SECTION):
        return "xs", entity.removeprefix(_CROSS_SECTION)
    name = entity.removeprefix(ENTITY)
    if not entity.startswith(LIFECYCLE_ENTITY) and name != entity:
        return "legacy", name.partition("@")[0]
    return "lifecycle", symbols.get(entity)


def _apply_corrections(
    found: dict[tuple[str, str], PriceDay],
    known: Mapping[tuple[str, str, str], str | None],
    symbols: Mapping[str, str],
    corrections: Mapping[tuple[str, str], Mapping[str, tuple[str, str | None]]],
) -> None:
    spans: dict[str, tuple[str, str]] = {}
    for entity, day in sorted(found):
        spans[entity] = (spans.get(entity, (day, day))[0], day)
    # Entities by kind and symbol: a whole-market log has thousands of each.
    named: dict[str, dict[str | None, list[str]]] = {"xs": {}, "legacy": {}, "lifecycle": {}}
    for entity in spans:
        kind, symbol = _entity_symbol(entity, symbols)
        named[kind].setdefault(symbol, []).append(entity)
    for (symbol, day), cells in sorted(corrections.items()):

        def spanning(entities: Iterable[str], day: str = day) -> list[str]:
            return [e for e in entities if spans[e][0] <= day <= spans[e][1]]

        for by_symbol in named.values():
            matches = spanning(by_symbol.get(symbol, ()))
            problem = "correction_ambiguous" if len(matches) > 1 else None
            if not matches:
                matches = spanning(by_symbol.get(None, ()))
                problem = "correction_unmapped"
            for entity in matches:
                key = (entity, day)
                record = found.get(key)
                if record is None:
                    if not any(text for text, _ in cells.values()):
                        continue  # nothing stored that day and nothing added
                    record = PriceDay(*key)
                if problem is None:
                    times = {column: known.get((*key, column)) for column in EVENTS}
                    found[key] = _corrected(record, times, cells)
                else:
                    found[key] = replace(record, event_problem=problem)


def _corrected(
    record: PriceDay,
    known: Mapping[str, str | None],
    cells: Mapping[str, tuple[str, str | None]],
) -> PriceDay:
    """The day after the corrections that are later than the cells they correct."""
    changes: dict[str, Any] = {}
    for column, (text, corrected_at) in cells.items():
        if getattr(record, column) is None:
            if not text:
                continue  # blank stays blank
        else:
            stored_at = known[column]
            if stored_at is None or corrected_at is None:
                return replace(record, event_problem="correction_malformed")  # no order to decide
            if parse_utc(corrected_at) <= parse_utc(stored_at):
                continue
        changes[column] = text or None
    if not changes:
        return record
    try:
        if changes.get("dividend") is not None:
            changes["dividend"] = float(changes["dividend"])
        after = replace(record, **changes)
        if after == record:
            return record
        split_multiplier(after.split)
        paid = after.dividend is not None
        if paid and not (math.isfinite(after.dividend) and after.dividend > 0):
            raise ValueError("a dividend must be positive")
        if dividend_type_has_cash(after.dividend_type or "") != paid:
            raise ValueError("dividend and dividend_type disagree")
    except (ValueError, ConnectorError):
        return replace(record, event_problem="correction_malformed")
    return after


def _usable(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def _pair_up(days: Iterable[PriceDay]) -> tuple[list[PricedPair], int]:
    """The priced pairs, and how many events are still open after a lifecycle's last close."""
    pairs: list[PricedPair] = []
    pending = 0
    previous: PriceDay | None = None  # the lifecycle's latest priced day
    carried: list[PriceDay] = []
    last_key: tuple[str, str] | None = None
    for current in sorted(days, key=lambda d: (d.lifecycle, d.day)):
        key = (current.lifecycle, current.day)
        if key == last_key:
            raise ValueError(f"two rows for {current.lifecycle} on {current.day}")
        last_key = key
        if previous is not None and previous.lifecycle != current.lifecycle:
            pending += len(carried)
            previous, carried = None, []
        if _usable(current.close):
            if previous is not None:
                pairs.append(PricedPair(previous, current, tuple(carried)))
            previous, carried = current, []
        elif previous is not None and (
            current.has_event or current.dividend_type or current.event_problem
        ):
            carried.append(current)
    return pairs, pending + len(carried)


def priced_pairs(days: Iterable[PriceDay]) -> list[PricedPair]:
    """Every lifecycle's consecutive priced days with the events carried between them: the pairs
    the audit checks. Two rows for one day are refused."""
    return _pair_up(days)[0]


def audit_corporate_actions(days: Iterable[PriceDay]) -> IntegrityReport:
    """Audit every lifecycle's consecutive priced days. Two rows for one day are refused. A
    lifecycle's first priced day has no return to audit."""
    days = list(days)
    counts = dict.fromkeys(COUNTED, 0)
    findings: list[Finding] = []
    clean: set[tuple[str, str]] = set()
    pairs, counts[CA_EVENT_PENDING] = _pair_up(days)
    for pair in pairs:
        before, current = pair.before, pair.current
        if not (_usable(before.adj_close) and _usable(current.adj_close)):
            counts[CA_NOT_CHECKED] += 1
            continue
        if before.adj_download is None or before.adj_download != current.adj_download:
            counts[CA_BASIS_MIXED] += 1
            continue
        finding = _check(pair)
        if finding is None:
            clean.add((current.lifecycle, current.day))
        else:
            counts[finding.code] += 1
            findings.append(finding)
    candidates = sum(_usable(day.close) for day in days)
    through = _latest({day.known_through for day in days})
    return IntegrityReport(candidates, counts, tuple(findings), frozenset(clean), through)


def _check(pair: PricedPair) -> Finding | None:
    before, current = pair.before, pair.current
    ratio = current.close / before.close
    implied = (current.adj_close / before.adj_close) / ratio
    unadjusted = abs(implied - 1.0) <= TOLERANCE + _EPSILON
    events = (*pair.carried, current)
    has_event = any(event.has_event for event in events)
    carried = "carried from " + ", ".join(e.day for e in pair.carried) if pair.carried else ""

    def finding(code: str, factor: float | None = None, detail: str = carried) -> Finding:
        return Finding(code, current.lifecycle, current.day, ratio - 1.0, implied, factor, detail)

    for event in events:
        if event.event_problem:
            return finding(CA_UNVERIFIABLE, detail=event.event_problem)
    if not has_event and not unadjusted:
        return finding(CA_UNEXPLAINED)
    try:
        factor = span_event_factor(
            before.close,
            current.split,
            current.dividend,
            current.dividend_type,
            carried=pair.carried,
        )
    except ReturnRefused as error:
        return finding(CA_UNVERIFIABLE, detail=error.code)
    if has_event:
        if abs(factor / implied - 1.0) > TOLERANCE + _EPSILON:
            return finding(CA_RATIO_MISMATCH, factor)
        if any(has_spin(event.dividend_type) for event in events):
            return finding(CA_SPIN_VALUE_OMITTED, factor)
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
    settled; exclusion of a settled row is the declaration's job, not this one's.

    This function does not see the label, so it cannot tell whether the label was computed before
    a correction the audit read. Compare ``report.known_through`` with the time the label's rows
    were read, as ``tessera_trading_panel.freeze_label`` does."""
    status = label_status(day, as_of)
    if status == "provisional" and not report.is_clean(lifecycle, day):
        raise LabelFreezeRefused(
            f"{LabelFreezeRefused.code}: {lifecycle} {day} is provisional at {as_of} and the "
            "integrity check is not clean for it"
        )
    return status
