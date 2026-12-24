"""Reading ``edgar.filing`` rows, and which filings were knowable at a time."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from ._common import EventsRefused, parse_day, parse_utc, text, utc_text

FILING_FIELD = "edgar.filing"
PAGES_FIELD = "edgar.filing_pages"
# The security master writes ``edgar.filing`` too, but only for the filings that can explain an
# ending. A count over them would be too low without any sign of it, so they are refused.
FILTERED_SOURCES = ("trading.secmaster.edgar",)
FILTERED_SIGNAL_FIELD = "edgar.filing_span"  # only that connector writes this field
FILTERED_SIGNAL_ATTRIBUTE = "confidence"  # and only its filing rows carry this attribute


@dataclass(frozen=True)
class FilingRelease:
    """One release of one filing row. ``form`` is empty only on a retraction."""

    entity: str
    accession: str
    filed: str
    known_at: str
    form: str = ""
    items: str = ""
    release: int = 0
    retracted: bool = False
    items_truncated: bool = False
    known: datetime = field(init=False, repr=False, compare=False)
    day: date = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        text(self.entity, "entity")
        text(self.accession, "accession (the row's dimension)")
        if not isinstance(self.retracted, bool):
            raise EventsRefused("row_malformed", "retracted must be a boolean")
        if not self.retracted:
            text(self.form, "form (the row's value)")
        if not isinstance(self.items, str):
            raise EventsRefused("row_malformed", "items must be text")
        if isinstance(self.release, bool) or not isinstance(self.release, int) or self.release < 0:
            raise EventsRefused("row_malformed", "release must be a non-negative integer")
        known = parse_utc(self.known_at, "known_at")
        object.__setattr__(self, "known", known)
        object.__setattr__(self, "known_at", utc_text(known))
        object.__setattr__(self, "day", parse_day(self.filed, "filed"))

    @property
    def order(self) -> tuple[datetime, int]:
        return (self.known, self.release)


@dataclass(frozen=True)
class PagesRow:
    """One release of what a download said about older submission pages: listed and read.

    ``key`` is the rest of the dated-row key: event time and dimension. ``complete`` is False on a
    retraction, which states no count."""

    entity: str
    key: tuple[datetime, str]
    known: datetime
    release: int
    complete: bool
    retracted: bool = False


def _read(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _known_at(row: Any) -> Any:
    stored = _read(row, "known_at")  # a connector Observation has only ``source_known_at``
    return _read(row, "source_known_at") if stored is None else stored


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EventsRefused("row_malformed", f"{name} must be a non-negative integer")
    return value


def _refuse_source(why: str) -> None:
    raise EventsRefused(
        "source_not_supported",
        f"{why}: the security master keeps only some filings, so counts would be too low; "
        "use rows of edgar.submissions from a log of their own",
    )


def _filing(row: Any) -> FilingRelease:
    try:
        attributes = dict(_read(row, "attributes") or {})
    except (TypeError, ValueError):
        raise EventsRefused("row_malformed", "attributes must be a mapping or pairs") from None
    source = _read(row, "source")
    if source in FILTERED_SOURCES:
        _refuse_source(f"a filing row has source {source}")
    if source is None and FILTERED_SIGNAL_ATTRIBUTE in attributes:  # an observation names none
        _refuse_source(f"a filing row has the attribute {FILTERED_SIGNAL_ATTRIBUTE}")
    release = _read(row, "release")
    retracted = _read(row, "retracted", False)
    return FilingRelease(
        entity=_read(row, "entity"),
        accession=_read(row, "dimension"),
        filed=parse_utc(_read(row, "event_time"), "event_time").date().isoformat(),
        known_at=_known_at(row),
        form="" if retracted is True else _read(row, "value"),
        items=attributes.get("items", ""),
        release=0 if release is None else release,
        retracted=retracted,
        items_truncated=attributes.get("items_truncated") == "true",
    )


def _pages(row: Any) -> PagesRow:
    release = _read(row, "release")
    release = 0 if release is None else _count(release, f"{PAGES_FIELD} release")
    retracted = _read(row, "retracted", False)
    if not isinstance(retracted, bool):
        raise EventsRefused("row_malformed", "retracted must be a boolean")
    dimension = _read(row, "dimension", "")
    if not isinstance(dimension, str):
        raise EventsRefused("row_malformed", "dimension must be text")
    complete = False
    if not retracted:
        try:
            value = json.loads(_read(row, "value"))
            expected, read = value["expected"], value["read"]
        except (TypeError, ValueError, KeyError, RecursionError):  # the last: nested too deeply
            raise EventsRefused(
                "row_malformed", f"{PAGES_FIELD} must hold expected and read"
            ) from None
        expected = _count(expected, f"{PAGES_FIELD} expected")
        complete = _count(read, f"{PAGES_FIELD} read") >= expected
    return PagesRow(
        entity=text(_read(row, "entity"), "entity"),
        key=(parse_utc(_read(row, "event_time"), "event_time"), dimension),
        known=parse_utc(_known_at(row), "known_at"),
        release=release,
        complete=complete,
        retracted=retracted,
    )


@dataclass
class Loaded:
    """The input, read once. Nothing here is yet selected by time."""

    rows: int = 0
    duplicates: int = 0
    ignored: Counter[str] = field(default_factory=Counter)
    pages_rows: int = 0
    releases: dict[str, list[FilingRelease]] = field(default_factory=dict)
    pages: dict[str, list[PagesRow]] = field(default_factory=dict)


def load(rows: Iterable[Any]) -> Loaded:
    """Read every row, whatever its time. A filing row that cannot be read is refused: one
    whose ``known_at`` is unusable cannot be placed before or after any ``as_of``. Any sign of a
    source that leaves filings out refuses the whole input."""
    if isinstance(rows, str | bytes | Mapping) or not isinstance(rows, Iterable):
        raise EventsRefused("row_malformed", "rows must be a list of rows")
    out = Loaded()
    seen: set[FilingRelease] = set()
    for item in rows:
        out.rows += 1
        if isinstance(item, FilingRelease):
            release = item
        else:
            row = item if isinstance(item, Mapping) else getattr(item, "row", item)
            name = _read(row, "field")
            if name == PAGES_FIELD:
                out.pages_rows += 1
                pages = _pages(row)
                out.pages.setdefault(pages.entity, []).append(pages)
                continue
            if name == FILTERED_SIGNAL_FIELD:
                _refuse_source(f"the input has {FILTERED_SIGNAL_FIELD} rows")
            if name != FILING_FIELD:
                out.ignored[name if isinstance(name, str) and name else "(no field)"] += 1
                continue
            release = _filing(row)
        if release in seen:
            out.duplicates += 1
            continue
        seen.add(release)
        out.releases.setdefault(release.entity, []).append(release)
    return out


def standing_pages(rows: Iterable[PagesRow], as_of: datetime | None = None) -> list[PagesRow]:
    """The page counts that stand at ``as_of`` (or after the whole input), oldest first.

    The latest known release of each key is selected first and retracted keys are dropped after
    that, so a retraction also withdraws the releases before it. On an exact tie the worst counts:
    unread pages, then a retraction, then pages read. Release numbers count separately for each
    key, so they never rank one key against another: of keys known at one time, unread pages
    come last."""

    def order(row: PagesRow) -> tuple[datetime, int, bool, bool]:
        return (row.known, row.release, not row.complete, not row.retracted)

    best: dict[tuple[datetime, str], PagesRow] = {}
    for row in rows:
        if as_of is not None and row.known > as_of:
            continue
        held = best.get(row.key)
        if held is None or order(row) > order(held):
            best[row.key] = row
    standing = (row for row in best.values() if not row.retracted)
    return sorted(standing, key=lambda row: (row.known, not row.complete, row.key))


def release_gaps(
    releases: Iterable[FilingRelease], as_of: datetime | None = None
) -> list[dict[str, Any]]:
    """Filing rows (known at ``as_of``, or at any time) whose release numbers skip one.

    A log numbers each row's releases 1, 2, 3, so a skipped number is a release this input does
    not hold. Release 0 means the number is unstated, and says nothing."""
    held: dict[tuple[str, str, str], set[int]] = {}
    for release in releases:
        if release.release and (as_of is None or release.known <= as_of):
            key = (release.entity, release.accession, release.filed)
            held.setdefault(key, set()).add(release.release)
    return [
        {"accession": accession, "entity": entity, "filed": filed, "releases": sorted(numbers)}
        for (entity, accession, filed), numbers in sorted(held.items())
        if len(numbers) != max(numbers)
    ]


@dataclass(frozen=True)
class Known:
    """One entity's filings as knowable at one time, and how they were selected."""

    filings: tuple[FilingRelease, ...] = ()
    retracted: int = 0
    superseded: int = 0
    not_yet_known_releases: int = 0
    not_yet_known_filings: int = 0


def known_filings(releases: Iterable[FilingRelease], as_of: datetime) -> Known:
    """Each filing's latest release with ``known_at <= as_of``, once per accession.

    Selection is per dated-row key (accession and filing date), as the log does it, so a
    retraction removes only the key it names. If a filing was re-dated and both keys stand, the
    one known later is used. Two different releases that tie have no order and are refused; so
    are two filing dates known at one time, because release numbers count per key."""
    best: dict[tuple[str, str], FilingRelease] = {}
    tied: set[tuple[str, str]] = set()
    seen = later = 0
    later_accessions = set()
    for release in releases:
        if release.known > as_of:
            later += 1
            later_accessions.add(release.accession)
            continue
        seen += 1
        key = (release.accession, release.filed)
        held = best.get(key)
        if held is None or release.order > held.order:
            best[key] = release
            tied.discard(key)
        elif release.order == held.order and release != held:
            tied.add(key)
    if tied:
        accession, filed = min(tied)
        raise EventsRefused(
            "release_ambiguous", f"{accession} ({filed}) has two different rows of equal rank"
        )
    live: dict[str, FilingRelease] = {}
    redated: set[str] = set()
    for release in best.values():
        if release.retracted:
            continue
        held = live.get(release.accession)
        if held is None or release.known > held.known:
            live[release.accession] = release
            redated.discard(release.accession)
        elif release.known == held.known:
            redated.add(release.accession)
    if redated:
        raise EventsRefused(
            "release_ambiguous", f"{min(redated)} has two filing dates known at the same time"
        )
    accessions = {accession for accession, _ in best}
    return Known(
        filings=tuple(sorted(live.values(), key=lambda r: (r.day, r.accession))),
        retracted=len(accessions) - len(live),
        superseded=seen - len(accessions),
        not_yet_known_releases=later,
        not_yet_known_filings=len(later_accessions - accessions),
    )
